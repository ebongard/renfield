#!/usr/bin/env python3
"""Measures the JSON-EXTRACTION jobs against a real model instead of guessing.

Six backend jobs hand a text to the chat model and expect strict JSON back.
None of them had a bench against a real model. This is one bench for all six,
chosen with `--suite` (default: all of them):

    docfacts   SchichtAExtractor._extract_llm          obligations + key facts of a document
    title      generate_document_title                 a document title from its facts
    paperless  PaperlessMetadataExtractor              correspondent, type, date, tags
    pdfsplit   pdf_split_detector._boundary_call       document boundaries in a batch scan
    minutes    MinutesExtractor.extract                decisions and action items of a meeting
    kgquery    KGRetrieval._extract_query_entities     proper names in a question

Nothing is reconstructed: every suite calls the REAL function, which builds
its prompt from `prompts/*.yaml`, sends it with its real options and thinking
switch, and parses the answer with its real parser. Only what is not the model
is replaced (see "What is stubbed").

What counts
-----------
For EVERY job, whatever the suite:
    json_valid     the raw model text is the JSON value, as sent
    salvaged       it is not, but the backend parser still got a result out of
                   it (it stripped a fence or prose, or repaired a cut-off
                   object) -- production survives these, a prompt should not
                   need them
    no_think_leak  no <think> / chat-template residue in the raw text
    schema_ok      the parsed value has the shape the prompt asks for
plus the checks of the suite, each reported separately as hits/possible:

    docfacts   ob_found / ob_kind / ob_amount / ob_legal_gate (expected
               obligations, matched by their date), ob_no_extra (no more
               obligations than the document has -- an instalment plan is NOT
               one obligation per instalment), facts_party / facts_date /
               facts_amount / facts_reference (expected key facts),
               excerpts_verbatim (every excerpt really is in the document),
               forbidden_absent (IBAN / Steuernummer not repeated)
    title      non_empty, length_ok (8..100 characters), keywords (issuer,
               document type, date), clean (no quotes, markdown, file name)
    paperless  correspondent, document_type, created_date, tags, title on
               what the MODEL wrote; correspondent_resolved /
               document_type_resolved on what the real server-side resolution
               made of it against the taxonomy
    pdfsplit   covers (the ranges cover the file gap-free as sent),
               covers_repaired (after the real gap repair), exact (the
               documents are exactly the true ones), starts_found /
               starts_right (recall and precision of the document starts)
    minutes    decisions, actions, owners, due (expected items found),
               no_extra, nothing_invented (no forbidden content),
               owners_named (every owner is a name the transcript carries),
               summary_present
    kgquery    entities (expected names found), exact (those and no others),
               no_generic (no generic term extracted), empty_when_none

An answer the backend parser could not use at all is `unparseable`: it stays in
the table, and it FAILS the checks that ask for the absence of something
(`no_extra`, `nothing_invented`, `forbidden_absent`, `empty_when_none`, ...) --
an answer nobody could read contains nothing and would pass each of them.

The checks are regexes and comparisons against a fixture -- blunt on purpose.
`--json-out` keeps the raw text of every job; read it before believing a
number.

What is stubbed, and why
------------------------
    paperless  `_fetch_taxonomy` (a Paperless instance over MCP) returns the
               fixture's taxonomy; `_fetch_learned_examples` (a database
               query) returns none. The model sees neither in production
               without examples either: the taxonomy is never in the prompt.
    pdfsplit   the page signals are built from fixture text instead of from a
               PDF (pypdfium, text-layer quality, blank-page rendering). The
               snippet, the signal line and the placeholders are the real
               ones.
    kgquery    `KGRetrieval` gets no database session; the method does not
               use one.
    title      the facts come from the fixture, not from a docfacts run, so
               the two suites do not depend on each other.
Everything else -- prompt, options, parser, validation -- is the backend's.

🛑 `--url` and `--model` have NO default
---------------------------------------
Point this ONLY at an endpoint its owner approved for it. A URL containing
`/v1` is used the way production uses llama-server (OpenAI-compatible);
anything else as an Ollama endpoint. Every fallback is switched off.

`--model` is the NAME sent with the call. llama-server ignores it, but the
backend decides from the name whether it switches thinking off (only for
names that look like qwen3 & co.) -- the banner line of a run says what was
sent.

    docker exec -w /<copy>/src/backend -e PYTHONPATH=/<copy>/src/backend \\
        renfield-backend python /<copy>/bin/measure-extraction.py \\
        --suite docfacts,title --url http://<approved-endpoint>/v1 \\
        --model <model> --reps 3 --json-out /tmp/extraction-<model>.json

`--dry-run` prints the prompt of the first selected case of each suite (all
selected with `--case`), runs every case through the real function and the
scoring with a canned answer, and calls nothing.

A failed call is reported as ERROR, never as a hit or a miss: most of these
functions swallow the exception and return an empty result.

The jobs are INTERLEAVED and shuffled across suites, cases and repetitions.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

COMMON = ("json_valid", "salvaged", "no_think_leak", "schema_ok")
RX = re.IGNORECASE | re.DOTALL


def _squish(text: Any) -> str:
    return " ".join(str(text or "").split())


def _found(pattern: str, text: Any) -> bool:
    return re.search(pattern, str(text or ""), RX) is not None


def _holds_a_list(payload: Any, keys: tuple[str, ...]) -> bool:
    """Does the answer object carry at least one of the lists the job is about?
    `{}`, `{"result": "none"}` and `{"decisions": {"a": 1}}` parse, and say as
    little as an answer that does not."""
    return isinstance(payload, dict) and any(isinstance(payload.get(k), list) for k in keys)


def _recall(hits: int, total: int) -> tuple[int, int] | None:
    """(hits, possible), or None when the case expects nothing here."""
    return (hits, total) if total else None


# ---------------------------------------------------------------------------
# docfacts -- SchichtAExtractor._extract_llm
# ---------------------------------------------------------------------------

class DocFacts:
    name = "docfacts"
    json_type = dict
    dry_reply = '{"obligations": [], "facts": []}'
    checks = ("ob_found", "ob_kind", "ob_amount", "ob_legal_gate", "ob_no_extra",
              "facts_party", "facts_date", "facts_amount", "facts_reference",
              "excerpts_verbatim", "forbidden_absent")
    absence_checks = ("ob_no_extra", "forbidden_absent")

    @staticmethod
    def usable(payload: Any) -> bool:
        return _holds_a_list(payload, ("obligations", "facts"))

    fact_groups = ("party", "date", "amount", "reference")
    fact_categories = ("party", "date", "amount", "identifier", "reference", "status", "other")

    def __init__(self, directory: Path):
        self.documents = json.loads((directory / "documents.json").read_text(encoding="utf-8"))
        self.cases = json.loads((directory / "docfacts.json").read_text(encoding="utf-8"))["cases"]
        for case in self.cases:
            if case["doc"] not in self.documents:
                sys.exit(f"docfacts/{case['id']}: unknown document {case['doc']!r}")
            for fact in case["expect"].get("facts", []):
                if fact["group"] not in self.fact_groups:
                    sys.exit(f"docfacts/{case['id']}: fact group must be one of {self.fact_groups}")

    def lang(self, case: dict) -> str:
        return self.documents[case["doc"]].get("lang", "de")

    async def run(self, case: dict, recorder) -> tuple[Any, Any]:
        from services.schicht_a_extractor import SchichtAExtractor, _parse_llm_json

        extractor = SchichtAExtractor(llm_client=recorder)
        try:
            # Fixtures carry no page info: the counted fallback cut (page_info_missing).
            facts = await extractor._extract_llm(self.documents[case["doc"]]["text"], lang=self.lang(case),
                                                 pages=None)
        except Exception:
            # A failed call (the recorder knows) or an answer the extractor
            # could not parse (it raises ValueError and the payload below is
            # None). Anything else is a fault of the bench, not of the model.
            # (Before any call -- no model configured, a fixture typo -- too.)
            if not recorder.failed and (not recorder.calls or _parse_llm_json(recorder.raw) is not None):
                raise
            facts = []
        return _parse_llm_json(recorder.raw), facts

    def schema_ok(self, payload: Any) -> bool:
        if not isinstance(payload, dict):
            return False
        obligations, facts = payload.get("obligations"), payload.get("facts")
        if not isinstance(obligations, list) or not isinstance(facts, list):
            return False
        for ob in obligations:
            if not (isinstance(ob, dict) and isinstance(ob.get("kind"), str)
                    and isinstance(ob.get("excerpt"), str)):
                return False
        for fact in facts:
            if not (isinstance(fact, dict) and fact.get("category") in self.fact_categories
                    and isinstance(fact.get("kind"), str) and len(fact["kind"]) <= 32
                    and isinstance(fact.get("value"), str) and isinstance(fact.get("excerpt"), str)):
                return False
        return True

    def score(self, case: dict, payload: Any, facts: list) -> tuple[dict, dict]:
        expect = case["expect"]
        text = _squish(self.documents[case["doc"]]["text"])
        obligations = [f for f in facts if f.category == "obligation"]
        others = [f for f in facts if f.category != "obligation"]

        found = kind_ok = amount_ok = gate_ok = 0
        amount_possible = 0
        missing: list[str] = []
        for exp in expect.get("obligations", []):
            if exp.get("date"):
                wanted = date.fromisoformat(exp["date"])
                match = next((o for o in obligations if o.obligation_date == wanted), None)
            else:
                match = next((o for o in obligations
                              if _found(exp["kind"], o.kind) or _found(exp["kind"], o.value)), None)
            amount_possible += 1 if exp.get("amount") is not None else 0
            if match is None:
                missing.append(f"obligation {exp.get('date') or exp.get('kind')}")
                continue
            found += 1
            kind_ok += _found(exp["kind"], match.kind) or (not exp.get("date"))
            if exp.get("amount") is not None and match.amount_value is not None:
                amount_ok += abs(match.amount_value - Decimal(str(exp["amount"]))) < Decimal("0.005")
            gate_ok += match.legal_gate == bool(exp.get("legal_gate"))
        n_ob = len(expect.get("obligations", []))

        group_hits: dict[str, list[int]] = {g: [0, 0] for g in self.fact_groups}
        for exp in expect.get("facts", []):
            hit = any(
                (exp.get("value") and (_found(exp["value"], f.value) or _found(exp["value"], f.normalized_value)))
                or (exp.get("amount") is not None and f.amount_value is not None
                    and abs(f.amount_value - Decimal(str(exp["amount"]))) < Decimal("0.005"))
                for f in others
            )
            group_hits[exp["group"]][0] += hit
            group_hits[exp["group"]][1] += 1
            if not hit:
                missing.append(f"{exp['group']} {exp.get('value') or exp.get('amount')}")

        excerpts = []
        if isinstance(payload, dict):
            for key in ("obligations", "facts"):
                entries = payload.get(key)
                for entry in entries if isinstance(entries, list) else []:
                    if isinstance(entry, dict) and isinstance(entry.get("excerpt"), str) and entry["excerpt"].strip():
                        excerpts.append(_squish(entry["excerpt"]))
        not_verbatim = [e for e in excerpts if e not in text]
        forbid = expect.get("forbid_values") or []
        repeated = [f.value for f in facts if any(_found(p, f.value) for p in forbid)]

        checks = {
            "ob_found": _recall(found, n_ob),
            "ob_kind": _recall(int(kind_ok), n_ob),
            "ob_amount": _recall(int(amount_ok), amount_possible),
            "ob_legal_gate": _recall(int(gate_ok), n_ob),
            "ob_no_extra": len(obligations) <= expect.get("max_obligations", n_ob),
            **{f"facts_{g}": _recall(*group_hits[g]) for g in self.fact_groups},
            "excerpts_verbatim": _recall(len(excerpts) - len(not_verbatim), len(excerpts)),
            "forbidden_absent": (not repeated) if forbid else None,
        }
        detail = {"missing": missing, "obligations_extracted": len(obligations),
                  "facts_extracted": len(others), "excerpts_not_in_document": not_verbatim,
                  "forbidden_repeated": repeated}
        return checks, detail

    def dump(self, facts: list) -> Any:
        return [f.model_dump(mode="json") for f in facts]


# ---------------------------------------------------------------------------
# title -- generate_document_title
# ---------------------------------------------------------------------------

class Title:
    name = "title"
    json_type = dict
    dry_reply = '{"title": ""}'
    checks = ("non_empty", "length_ok", "keywords", "clean")
    unclean = re.compile(r"[\"„“”‚‘’'`*#_\n]|\.(pdf|docx?|jpe?g|png)\b", re.IGNORECASE)

    def __init__(self, directory: Path):
        self.cases = json.loads((directory / "title.json").read_text(encoding="utf-8"))["cases"]

    def lang(self, case: dict) -> str:
        return case.get("lang", "de")

    def _facts(self, case: dict) -> list:
        from services.schicht_a_extractor import ExtractedFact

        return [
            ExtractedFact(
                category=f["category"], kind=f["kind"], value=f["value"],
                obligation_date=date.fromisoformat(f["date"]) if f.get("date") else None,
                amount_value=Decimal(str(f["amount"])) if f.get("amount") is not None else None,
                amount_currency=f.get("currency"), source="llm",
            )
            for f in case["facts"]
        ]

    async def run(self, case: dict, recorder) -> tuple[Any, Any]:
        from services.schicht_a_extractor import _parse_llm_json, generate_document_title

        title = await generate_document_title(self._facts(case), lang=self.lang(case), llm_client=recorder)
        return _parse_llm_json(recorder.raw), title

    def schema_ok(self, payload: Any) -> bool:
        return isinstance(payload, dict) and isinstance(payload.get("title"), str)

    def score(self, case: dict, payload: Any, title: str | None) -> tuple[dict, dict]:
        title = title or ""
        as_written = payload.get("title") if isinstance(payload, dict) else None
        as_written = as_written if isinstance(as_written, str) else ""
        keywords = case.get("keywords", [])
        missing = [k for k in keywords if not _found(k, title)]
        checks = {
            "non_empty": bool(title),
            "length_ok": 8 <= len(title) <= 100,
            "keywords": _recall(len(keywords) - len(missing), len(keywords)),
            # On the title as the MODEL wrote it: the function strips outer
            # double quotes itself and would hide them.
            "clean": bool(as_written) and self.unclean.search(as_written) is None,
        }
        return checks, {"missing": missing, "length": len(title)}

    def dump(self, title: str | None) -> Any:
        return title


# ---------------------------------------------------------------------------
# paperless -- PaperlessMetadataExtractor.extract_from_doc_text
# ---------------------------------------------------------------------------

class Paperless:
    name = "paperless"
    json_type = dict
    dry_reply = "{}"
    checks = ("correspondent", "correspondent_resolved", "document_type", "document_type_resolved",
              "created_date", "tags", "title")

    def __init__(self, directory: Path):
        self.documents = json.loads((directory / "documents.json").read_text(encoding="utf-8"))
        data = json.loads((directory / "paperless.json").read_text(encoding="utf-8"))
        self.cases, self.taxonomy = data["cases"], data["taxonomy"]
        for case in self.cases:
            if case["doc"] not in self.documents:
                sys.exit(f"paperless/{case['id']}: unknown document {case['doc']!r}")
            for key, field in (("correspondent_canonical", "correspondents"),
                               ("document_type_canonical", "document_types")):
                value = case["expect"].get(key)
                if value and value not in self.taxonomy[field]:
                    sys.exit(f"paperless/{case['id']}: {key} {value!r} is not in the taxonomy")

    def lang(self, case: dict) -> str:
        return case.get("lang") or self.documents[case["doc"]].get("lang", "de")

    async def run(self, case: dict, recorder) -> tuple[Any, Any]:
        from services.paperless_metadata_extractor import (
            PaperlessMetadataExtractor,
            PaperlessTaxonomy,
            _parse_llm_json,
        )

        taxonomy = PaperlessTaxonomy(**self.taxonomy)
        extractor = PaperlessMetadataExtractor(llm_client=recorder)

        async def _taxonomy():  # stands in for the MCP round trip to Paperless
            return taxonomy

        async def _no_examples(_doc_text, _user_id):  # stands in for the database query
            return []

        extractor._fetch_taxonomy = _taxonomy
        extractor._fetch_learned_examples = _no_examples
        result = await extractor.extract_from_doc_text(
            self.documents[case["doc"]]["text"], lang=self.lang(case))
        return _parse_llm_json(recorder.raw), result

    def schema_ok(self, payload: Any) -> bool:
        from pydantic import ValidationError

        from services.paperless_metadata_extractor import PaperlessMetadata

        if not isinstance(payload, dict):
            return False
        if not {"title", "correspondent", "document_type", "tags", "created_date"} <= set(payload):
            return False
        candidate = {k: v for k, v in payload.items() if k not in ("new_entry_proposals", "resolutions")}
        try:
            PaperlessMetadata(**candidate)
        except ValidationError:
            return False
        return True

    def score(self, case: dict, payload: Any, result: Any) -> tuple[dict, dict]:
        expect = case["expect"]
        payload = payload if isinstance(payload, dict) else {}
        metadata = result.metadata
        tags = payload.get("tags") if isinstance(payload.get("tags"), list) else []
        tags = [t for t in tags if isinstance(t, str)]
        title_patterns = expect.get("title", [])
        created = metadata.created_date.isoformat() if metadata.created_date else None

        def resolved(key: str, value: str | None) -> bool | None:
            return (value == expect[key]) if expect.get(key) else None

        checks = {
            "correspondent": _found(expect["correspondent"], payload.get("correspondent")),
            "correspondent_resolved": resolved("correspondent_canonical", metadata.correspondent),
            "document_type": _found(expect["document_type"], payload.get("document_type")),
            "document_type_resolved": resolved("document_type_canonical", metadata.document_type),
            "created_date": created == expect["created_date"],
            "tags": 1 <= len(tags) <= 5 and any(_found(p, t) for p in expect["tags_any"] for t in tags),
            "title": bool(payload.get("title")) and all(_found(p, payload.get("title")) for p in title_patterns),
        }
        detail = {
            "error": result.error,
            "resolutions": [r.model_dump(mode="json") for r in metadata.resolutions],
            "created_date": created,
        }
        return checks, detail

    def dump(self, result: Any) -> Any:
        return result.metadata.model_dump(mode="json")


# ---------------------------------------------------------------------------
# pdfsplit -- pdf_split_detector._boundary_call
# ---------------------------------------------------------------------------

class PdfSplit:
    name = "pdfsplit"
    json_type = dict
    dry_reply = '{"documents": []}'
    checks = ("covers", "covers_repaired", "exact", "starts_found", "starts_right")

    def __init__(self, directory: Path):
        self.cases = json.loads((directory / "pdfsplit.json").read_text(encoding="utf-8"))["cases"]
        for case in self.cases:
            expected = 1
            for first, last in case["documents"]:
                if first != expected or last < first:
                    sys.exit(f"pdfsplit/{case['id']}: documents must cover the pages in order")
                expected = last + 1
            if expected != len(case["pages"]) + 1:
                sys.exit(f"pdfsplit/{case['id']}: documents do not cover all {len(case['pages'])} pages")

    def lang(self, case: dict) -> str:
        return case.get("lang", "de")

    def _lines(self, case: dict) -> list[str]:
        """The signal lines the detector would build -- from fixture text
        instead of from a PDF's text layer."""
        from services import pdf_split_detector as detector

        lines = []
        for number, page in enumerate(case["pages"], start=1):
            if isinstance(page, dict) and page.get("blank"):
                signal = detector.PageSignal(page=number, text=detector._PLACEHOLDER_BLANK,
                                             quality_ok=True, blank=True)
            elif isinstance(page, dict) and page.get("unreadable"):
                signal = detector.PageSignal(page=number, text=detector._PLACEHOLDER_UNREADABLE,
                                             quality_ok=False)
            else:
                signal = detector.PageSignal(page=number, text=detector._snippet(page), quality_ok=True)
            lines.append(detector._signal_line(signal))
        return lines

    async def run(self, case: dict, recorder) -> tuple[Any, Any]:
        from services import pdf_split_detector as detector

        try:
            raw = await detector._boundary_call(
                self._lines(case), start_page=1, end_page=len(case["pages"]),
                carry_start=None, llm_client=recorder, lang=self.lang(case))
        except Exception:
            if not recorder.failed:
                raise  # not the call: a fault of the bench, not a model miss
            raw = None
        return raw, raw

    def schema_ok(self, payload: Any) -> bool:
        if not isinstance(payload, dict) or not isinstance(payload.get("documents"), list):
            return False
        if not payload["documents"]:
            return False
        for entry in payload["documents"]:
            if not (isinstance(entry, dict)
                    and isinstance(entry.get("start_page"), int) and isinstance(entry.get("end_page"), int)
                    and isinstance(entry.get("title"), str) and isinstance(entry.get("doc_type"), str)
                    and isinstance(entry.get("confidence"), (int, float))):
                return False
        return True

    def score(self, case: dict, payload: Any, raw: Any) -> tuple[dict, dict]:
        from services import pdf_split_detector as detector

        last = len(case["pages"])
        strict = detector.validate_boundaries(raw, 1, last)
        # What the detector really uses: gaps of blank backs fall to the
        # preceding document.
        repaired = detector.validate_boundaries(raw, 1, last, absorb_gaps=True)
        got = [[p.start_page, p.end_page] for p in repaired or []]
        true_starts = {first for first, _ in case["documents"]} - {1}
        got_starts = {first for first, _ in got} - {1}
        checks = {
            "covers": strict is not None,
            "covers_repaired": repaired is not None,
            "exact": got == [list(d) for d in case["documents"]],
            "starts_found": _recall(len(true_starts & got_starts), len(true_starts)),
            "starts_right": _recall(len(true_starts & got_starts), len(got_starts)),
        }
        return checks, {"got": got, "expected": case["documents"]}

    def dump(self, raw: Any) -> Any:
        return raw


# ---------------------------------------------------------------------------
# minutes -- MinutesExtractor.extract
# ---------------------------------------------------------------------------

class Minutes:
    name = "minutes"
    json_type = dict
    dry_reply = '{"summary": "", "decisions": [], "action_items": []}'
    checks = ("decisions", "actions", "owners", "due", "no_extra", "nothing_invented",
              "owners_named", "summary_present")
    absence_checks = ("no_extra", "nothing_invented")

    @staticmethod
    def usable(payload: Any) -> bool:
        return _holds_a_list(payload, ("decisions", "action_items"))

    def __init__(self, directory: Path):
        self.cases = json.loads((directory / "minutes.json").read_text(encoding="utf-8"))["cases"]

    def lang(self, case: dict) -> str:
        return case.get("lang", "de")

    async def run(self, case: dict, recorder) -> tuple[Any, Any]:
        from services.meeting_minutes import MinutesExtractor, _parse_llm_json

        minutes = await MinutesExtractor(llm_client=recorder).extract(case["segments"], lang=self.lang(case))
        return _parse_llm_json(recorder.raw), minutes

    def schema_ok(self, payload: Any) -> bool:
        if not isinstance(payload, dict) or not isinstance(payload.get("summary"), str):
            return False
        for key in ("decisions", "action_items"):
            entries = payload.get(key)
            if not isinstance(entries, list):
                return False
            if not all(isinstance(e, dict) and isinstance(e.get("text"), str) for e in entries):
                return False
        return True

    def score(self, case: dict, payload: Any, minutes: dict) -> tuple[dict, dict]:
        expect = case["expect"]
        decisions, actions = minutes["decisions"], minutes["action_items"]
        missing: list[str] = []

        decision_hits = 0
        for pattern in expect.get("decisions", []):
            hit = any(_found(pattern, d["text"]) for d in decisions)
            decision_hits += hit
            if not hit:
                missing.append(f"decision {pattern}")

        action_hits = owner_hits = owner_possible = due_hits = due_possible = 0
        for exp in expect.get("action_items", []):
            owner_possible += 1 if "owner" in exp else 0
            due_possible += 1 if "due" in exp else 0
            match = next((a for a in actions if _found(exp["text"], a["text"])), None)
            if match is None:
                missing.append(f"action {exp['text']}")
                continue
            action_hits += 1
            if "owner" in exp:
                owner_hits += _found(exp["owner"], match["owner"])
            if "due" in exp:
                # The hint may sit in the text instead of in `due_hint`.
                due_hits += _found(exp["due"], match["due_hint"]) or _found(exp["due"], match["text"])

        transcript = " ".join(f"{s.get('speaker', '')} {s.get('text', '')}" for s in case["segments"]).lower()
        owners = [d["made_by"] for d in decisions if d["made_by"]] + [a["owner"] for a in actions if a["owner"]]
        unnamed = [o for o in owners
                   if not any(len(w) >= 3 and w in transcript for w in re.findall(r"\w+", o.lower()))]
        blob = json.dumps(minutes, ensure_ascii=False)
        invented = [p for p in expect.get("forbid", []) if _found(p, blob)]
        checks = {
            "decisions": _recall(decision_hits, len(expect.get("decisions", []))),
            "actions": _recall(action_hits, len(expect.get("action_items", []))),
            "owners": _recall(owner_hits, owner_possible),
            "due": _recall(due_hits, due_possible),
            "no_extra": len(decisions) <= expect.get("max_decisions", 99)
            and len(actions) <= expect.get("max_action_items", 99),
            "nothing_invented": (not invented) if expect.get("forbid") else None,
            "owners_named": (not unnamed) if owners else None,
            "summary_present": bool(minutes["summary"]),
        }
        detail = {"missing": missing, "forbidden_found": invented, "owners_not_in_transcript": unnamed,
                  "decisions_extracted": len(decisions), "actions_extracted": len(actions)}
        return checks, detail

    def dump(self, minutes: dict) -> Any:
        return minutes


# ---------------------------------------------------------------------------
# kgquery -- KGRetrieval._extract_query_entities
# ---------------------------------------------------------------------------

class KgQuery:
    name = "kgquery"
    json_type = list
    dry_reply = "[]"
    checks = ("entities", "exact", "no_generic", "empty_when_none")
    # `exact` too: with nothing expected it is "nothing extra", which holds
    # for an answer that could not be read.
    absence_checks = ("exact", "no_generic", "empty_when_none")

    def __init__(self, directory: Path):
        self.cases = json.loads((directory / "kgquery.json").read_text(encoding="utf-8"))["cases"]

    def lang(self, case: dict) -> str:
        return case.get("lang", "de")

    async def run(self, case: dict, recorder) -> tuple[Any, Any]:
        from services.kg_retrieval import KGRetrieval

        retrieval = KGRetrieval(None)  # the method reads no database
        retrieval._chat_client = recorder
        names = await retrieval._extract_query_entities(case["query"], lang=self.lang(case))
        # The method returns [] for "no names" AND for "could not parse", so
        # a parsed value exists for certain only when it is non-empty or the
        # raw text holds a JSON list -- bare, fenced or with prose around it,
        # all of which the method reads.
        from _llm_quality_bench import contains_json

        parsed = names if (names or contains_json(recorder.raw, list)) else None
        return parsed, names

    def schema_ok(self, payload: Any) -> bool:
        return isinstance(payload, list) and all(isinstance(n, str) for n in payload)

    @staticmethod
    def _same(a: str, b: str) -> bool:
        a, b = _squish(a).lower(), _squish(b).lower()
        return bool(a) and bool(b) and (a in b or b in a)

    def score(self, case: dict, payload: Any, names: list[str]) -> tuple[dict, dict]:
        expect, forbid = case.get("expect", []), case.get("forbid", [])
        missing = [e for e in expect if not any(self._same(e, n) for n in names)]
        extra = [n for n in names if not any(self._same(e, n) for e in expect)]
        generic = [n for n in names if any(_squish(n).lower() == _squish(f).lower() for f in forbid)]
        checks = {
            "entities": _recall(len(expect) - len(missing), len(expect)),
            "exact": not missing and not extra,
            "no_generic": (not generic) if forbid else None,
            "empty_when_none": (not names) if not expect else None,
        }
        return checks, {"missing": missing, "extra": extra, "generic": generic}

    def dump(self, names: list[str]) -> Any:
        return names


SUITES = {cls.name: cls for cls in (DocFacts, Title, Paperless, PdfSplit, Minutes, KgQuery)}


def _add(totals: dict, key: tuple, verdict: Any) -> None:
    if verdict is None:
        return
    hits, possible = (int(verdict[0]), int(verdict[1])) if isinstance(verdict, (tuple, list)) else (int(bool(verdict)), 1)
    totals[key][0] += hits
    totals[key][1] += possible


def _cell(pair: list[int]) -> str:
    return f"{pair[0]}/{pair[1]}" if pair[1] else "-"


async def run_job(suite, case: dict, recorder) -> dict:
    """One job: the real function, then the common and the suite checks.

    `ERROR` is a job that is no measurement: the call did not come back, or
    the function under test or the scoring raised. The second kind carries the
    exception in `error` and is printed with the report -- it is a fault of the
    bench or the fixture, or the backend choking on what the model sent, and
    which of the two is not for a silent "miss" to decide. An answer that came
    back and could not be parsed IS a measurement: `unparseable`, and it
    passes none of the suite's absence checks. Neither does `unusable`: an
    object that parsed and carries none of the lists the job is about."""
    from _llm_quality_bench import ERROR, fail_unparsed, json_flags, no_think_leak

    recorder.reset(suite.dry_reply)
    base = {"suite": suite.name, "case": case["id"], "lang": suite.lang(case)}
    try:
        payload, result = await suite.run(case, recorder)
        answered = recorder.answered
        checks, detail = suite.score(case, payload, result) if answered else (None, None)
    except Exception as exc:
        return {**base, **recorder.snapshot(), "outcome": ERROR, "parsed": None, "payload": None,
                "checks": None, "raised": True, "error": f"{type(exc).__name__}: {exc}"}
    record = {**base, **recorder.snapshot()}
    if not answered:
        record.update(outcome=ERROR, parsed=None, payload=None, checks=None)
        return record
    usable = getattr(suite, "usable", lambda value: value is not None)(payload)
    if not usable:
        checks = fail_unparsed(checks, getattr(suite, "absence_checks", ()))
    record.update(
        outcome="unparseable" if payload is None else ("ok" if usable else "unusable"),
        payload=payload,
        parsed=suite.dump(result),
        checks={**json_flags(recorder.raw, payload, suite.json_type),
                "no_think_leak": no_think_leak(recorder.raw),
                "schema_ok": suite.schema_ok(payload), **checks},
        detail=detail,
        truncated=recorder.truncated,
    )
    return record


def report(suite, cases: list[dict], records: list[dict], reps: int) -> None:
    from _llm_quality_bench import ERROR, median

    names = COMMON + suite.checks
    width = max(len(n) for n in names) + 1
    mine = [r for r in records if r["suite"] == suite.name]
    print(f"\n===== {suite.name}: {len(cases)} case(s) x {reps} rep(s) =====")
    print(f"{'case':38} " + " ".join(f"{n:>{width}}" for n in names) + f" {'sec':>6}")
    totals: dict[tuple, list[int]] = defaultdict(lambda: [0, 0])
    for case in cases:
        answered = [r for r in mine if r["case"] == case["id"] and r["outcome"] != ERROR]
        errors = sum(1 for r in mine if r["case"] == case["id"] and r["outcome"] == ERROR)
        row: dict[tuple, list[int]] = defaultdict(lambda: [0, 0])
        for record in answered:
            for name in names:
                _add(row, (name,), record["checks"][name])
                _add(totals, (name,), record["checks"][name])
        print(f"{case['id'][:38]:38} " + " ".join(f"{_cell(row[(n,)]):>{width}}" for n in names)
              + f" {median([r['latency_s'] for r in answered]):6.1f}"
              + (f"  {ERROR}x{errors}" if errors else ""))
    print(f"{'TOTAL':38} " + " ".join(f"{_cell(totals[(n,)]):>{width}}" for n in names)
          + f" {median([r['latency_s'] for r in mine if r['outcome'] != ERROR]):6.1f}")
    unparseable = sum(1 for r in mine if r["outcome"] == "unparseable")
    truncated = sum(1 for r in mine if r.get("truncated"))
    if unparseable:
        print(f"  {unparseable} answer(s) the backend parser could not use at all")
    unusable = sum(1 for r in mine if r["outcome"] == "unusable")
    if unusable:
        print(f"  {unusable} answer(s) that parsed and hold none of the lists asked for")
    if truncated:
        print(f"  {truncated} answer(s) cut off at the output-token cap (done_reason=length)")


async def main() -> int:
    from _llm_quality_bench import (
        ERROR,
        Recorder,
        add_endpoint_args,
        endpoint_banner,
        pin_endpoint,
        print_messages,
        quiet_backend_logs,
        repetition_note,
        saved_on_failure,
        shuffled_jobs,
        write_json_out,
    )

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_endpoint_args(ap, required=True)
    ap.add_argument("--suite", default="all",
                    help=f"comma-separated: {', '.join(SUITES)} (default: all)")
    ap.add_argument("--cases", default=str(ROOT / "bin" / "extraction-cases"),
                    help="directory with the suite fixtures")
    ap.add_argument("--case", action="append", help="only this case id (repeatable; applies to every suite)")
    ap.add_argument("--limit", type=int, help="only the first N selected cases of each suite")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not args.dry_run and not (args.url and args.model):
        ap.error("--url and --model are both required (or use --dry-run)")
    wanted = list(SUITES) if args.suite == "all" else [s.strip() for s in args.suite.split(",") if s.strip()]
    unknown = [s for s in wanted if s not in SUITES]
    if unknown:
        ap.error(f"unknown suite(s) {unknown}; choose from {list(SUITES)}")

    quiet_backend_logs(args.verbose)
    # One endpoint, no way around it -- before any backend module builds a client.
    style = pin_endpoint(None if args.dry_run else args.url, args.model or "dry-run")
    from utils.llm_client import get_default_client

    suites = {name: SUITES[name](Path(args.cases)) for name in wanted}
    selected: dict[str, list[dict]] = {}
    for name, suite in suites.items():
        cases = suite.cases
        if args.case:
            cases = [c for c in cases if c["id"] in args.case]
        selected[name] = cases[:args.limit] if args.limit else cases
    if not any(selected.values()):
        sys.exit("no case selected")

    # Every one of the six jobs runs on the default (chat) tier in production.
    recorder = Recorder(None if args.dry_run else get_default_client(), timeout=args.timeout)

    if args.dry_run:
        for name, suite in suites.items():
            for index, case in enumerate(selected[name]):
                record = await run_job(suite, case, recorder)
                if index == 0 or args.case:
                    print_messages(f"{name} / {case['id']} ({suite.lang(case)})", record)
            print(f"dry run: {name}: {len(selected[name])} case(s), "
                  f"{len(selected[name]) * args.reps} job(s) at --reps {args.reps}\n")
        print("nothing was called")
        return 0

    by_key = {(name, case["id"]): case for name in suites for case in selected[name]}
    jobs = shuffled_jobs(list(by_key), args.reps, args.seed)
    records: list[dict] = []
    meta = {"bench": "extraction", "suites": wanted, "model": args.model, "url": args.url,
            "url_style": style, "reps": args.reps, "seed": args.seed, "cases_dir": args.cases}
    with saved_on_failure(args.json_out, meta, records):
        for n, ((name, cid), rep) in enumerate(jobs, start=1):
            record = await run_job(suites[name], by_key[(name, cid)], recorder)
            record["rep"] = rep
            records.append(record)
            print(f"\r{n}/{len(jobs)}", end="", file=sys.stderr)
    print(file=sys.stderr)
    # Before the report: a fault in the printing must not cost a finished run.
    write_json_out(args.json_out, {**meta, "complete": True,
                                   "errors": sum(1 for r in records if r["outcome"] == ERROR)}, records)

    print(endpoint_banner(args.url, args.model, style))
    print("EXTRACTION CALLS ONLY -- one LLM call per job, with the real prompt, options and "
          "parser; what feeds the call in production (OCR, retrieval, taxonomy) is fixture.")
    for name, suite in suites.items():
        if selected[name]:
            report(suite, selected[name], records, args.reps)
    note = repetition_note(args.reps, [(r.get("options") or {}).get("temperature") for r in records])
    if note:
        print(f"\n{note}")
    errors = sum(1 for r in records if r["outcome"] == ERROR)
    raised = sorted({f"{r['suite']}/{r['case']}: {r['error']}" for r in records if r.get("raised")})
    if errors:
        print(f"\n🛑 {errors} job(s) are not a measurement: the call did not come back"
              + (", or the code raised:" if raised else ""))
        for line in raised:
            print(f"   {line}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
