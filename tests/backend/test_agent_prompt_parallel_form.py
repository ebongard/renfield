"""de and en agent prompts teach the same parallel form (#1722).

Every de ``agent_prompt*`` variant shows ``{"actions": [...]}`` and allows "EIN Tool (oder
mehrere UNABHAENGIGE Tools gleichzeitig)"; the en variants showed the form 0 times and said
"Call EXACTLY ONE tool per response". The parallel branch carries the guards of the single
path since #1725 (``tests/backend/test_agent_parallel_guards.py``) and runs for every de
turn already, so en is brought to the same text rather than de taken back.

Held here, per variant: both languages show the form equally often, the shown form is one
``_is_parallel_shape`` accepts (prompt and parser agree), and neither language keeps a rule
that forbids what its own example shows. A unit test proves the text is in the prompt, not
that the model follows it.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

AGENT_YAML = Path(__file__).resolve().parents[2] / "src" / "backend" / "prompts" / "agent.yaml"

# The example line as the catalogue carries it (format braces doubled).
_FORM_LINE = re.compile(r'^\s*(\{\{"actions": \[.*)$', re.MULTILINE)
# A rule that allows exactly one tool and nothing else contradicts the example.
_ONE_ONLY = re.compile(r"Call EXACTLY ONE tool per response|Rufe pro Antwort GENAU EIN Tool auf")
_ALLOWS_SEVERAL = {
    "de": "Rufe pro Antwort EIN Tool auf (oder mehrere UNABHAENGIGE Tools gleichzeitig)",
    "en": "Call ONE tool per response (or several INDEPENDENT tools at once)",
}


def _catalogue() -> dict:
    return yaml.safe_load(AGENT_YAML.read_text(encoding="utf-8"))


def _variants(cat: dict) -> list[str]:
    return sorted(k for k in cat["de"] if k.startswith("agent_prompt"))


def _forms(text: str) -> list[dict]:
    """The parallel examples of a prompt, parsed: doubled braces undone, the
    ``{...}`` parameter placeholder made an empty object."""
    parsed = []
    for line in _FORM_LINE.findall(text):
        raw = line.replace("{{", "{").replace("}}", "}").replace("{...}", "{}")
        parsed.append(json.loads(raw))
    return parsed


def _teaches_parallel(text: str, lang: str) -> bool:
    return bool(_forms(text)) and _ALLOWS_SEVERAL[lang] in text and not _ONE_ONLY.search(text)


@pytest.mark.unit
def test_every_variant_exists_in_both_languages():
    cat = _catalogue()
    assert _variants(cat) == sorted(k for k in cat["en"] if k.startswith("agent_prompt"))
    # agent_prompt_rental (role `rental`, the rental plugin's tools) is the eighth.
    assert len(_variants(cat)) == 8


@pytest.mark.unit
@pytest.mark.parametrize("variant", _variants(_catalogue()))
def test_de_and_en_teach_the_parallel_form_alike(variant):
    cat = _catalogue()
    de, en = cat["de"][variant], cat["en"][variant]
    assert _teaches_parallel(de, "de"), variant
    assert _teaches_parallel(en, "en"), variant
    assert len(_forms(de)) == len(_forms(en))
    # Same structure, only the free-text reason differs by language.
    strip = lambda form: {k: v for k, v in form.items() if k != "reason"}  # noqa: E731
    assert [strip(f) for f in _forms(de)] == [strip(f) for f in _forms(en)]


@pytest.mark.unit
@pytest.mark.parametrize("variant", _variants(_catalogue()))
def test_the_taught_form_is_the_one_the_loop_accepts(variant, monkeypatch):
    from services import agent_service
    monkeypatch.setattr(agent_service.settings, "agent_parallel_tools", True)
    for lang in ("de", "en"):
        for form in _forms(_catalogue()[lang][variant]):
            assert "action" not in form
            assert agent_service._is_parallel_shape(form), (variant, lang)


@pytest.mark.unit
def test_negative_control_the_detector_sees_the_old_en_prompt():
    """The check fails on what en said before: no example and the one-tool-only rule.
    Each defect on its own is enough."""
    en = _catalogue()["en"]["agent_prompt"]
    no_example = _FORM_LINE.sub("", en)
    one_only = en.replace(_ALLOWS_SEVERAL["en"], "Call EXACTLY ONE tool per response")
    assert _teaches_parallel(en, "en")
    assert not _teaches_parallel(no_example, "en")
    assert not _teaches_parallel(one_only, "en")
    # A de text is not accepted as the en rule and vice versa.
    assert not _teaches_parallel(_catalogue()["de"]["agent_prompt"], "en")
