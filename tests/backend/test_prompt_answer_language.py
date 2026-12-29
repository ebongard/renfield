"""The answer-language instruction follows the turn, also for it/fr (#1799).

The catalogues have only de/en; an it/fr turn reads the default-language catalogue
(``prompt_manager`` fallback, docs/MULTILANGUAGE.md). Its rule said "Die finale Antwort muss
natürlich und auf Deutsch sein", so Italian and French users were told to get German answers.
A prompt now states the reply language as ``{answer_language}``; ``PromptManager.get`` fills
it with the REQUESTED language, named in the language of the served catalogue.
"""
from __future__ import annotations

import pytest

from services.prompt_manager import (
    ANSWER_LANGUAGE_PLACEHOLDER,
    LANGUAGE_NAMES,
    PromptManager,
    answer_language_name,
)

AGENT_VARIANTS = (
    "agent_prompt", "agent_prompt_smart_home", "agent_prompt_research",
    "agent_prompt_documents", "agent_prompt_media", "agent_prompt_workflow",
    "agent_prompt_routine", "agent_prompt_rental",
)
# Every prompt that tells the model which language to answer in.
ANSWER_LANGUAGE_KEYS = (
    *(("agent", k) for k in AGENT_VARIANTS),
    ("agent", "summary_prompt"),
    ("agent", "summary_prompt_failed"),
    ("agent", "summary_prompt_partial"),
    ("agent", "summary_system_message"),
    ("chat", "system_prompt"),
    ("chat", "rag_system_prompt"),
)
# How the served catalogue says "in <language>".
PHRASE = {"de": "auf {}", "en": "in {}"}


def _pm(default_lang: str) -> PromptManager:
    return PromptManager(default_lang=default_lang)


@pytest.mark.unit
@pytest.mark.parametrize("file,key", ANSWER_LANGUAGE_KEYS)
def test_every_answer_language_statement_uses_the_placeholder(file, key):
    raw = _pm("de").get_all(file)
    for lang in ("de", "en"):
        assert ANSWER_LANGUAGE_PLACEHOLDER in raw[lang][key], (file, key, lang)


@pytest.mark.unit
@pytest.mark.parametrize("turn_lang", ["it", "fr"])
@pytest.mark.parametrize("default_lang", ["de", "en"])
@pytest.mark.parametrize("file,key", ANSWER_LANGUAGE_KEYS)
def test_an_it_fr_turn_is_told_its_own_language(file, key, turn_lang, default_lang):
    text = _pm(default_lang).get(file, key, lang=turn_lang, message="x", results="y")
    wanted = PHRASE[default_lang].format(LANGUAGE_NAMES[default_lang][turn_lang])
    catalogue_own = PHRASE[default_lang].format(LANGUAGE_NAMES[default_lang][default_lang])
    assert wanted in text
    assert catalogue_own not in text
    assert ANSWER_LANGUAGE_PLACEHOLDER not in text


@pytest.mark.unit
def test_the_agent_rule_names_italian_and_french_in_the_served_catalogue():
    de, en = _pm("de"), _pm("en")
    assert "Die finale Antwort muss natürlich und auf Italienisch sein" in de.get(
        "agent", "agent_prompt", lang="it")
    assert "Die finale Antwort muss natürlich und auf Französisch sein" in de.get(
        "agent", "agent_prompt", lang="fr")
    assert "The final answer must be natural and in Italian" in en.get(
        "agent", "agent_prompt", lang="it")
    assert "The final answer must be natural and in French" in en.get(
        "agent", "agent_prompt", lang="fr")


@pytest.mark.unit
@pytest.mark.parametrize("file,key", ANSWER_LANGUAGE_KEYS)
def test_negative_control_de_and_en_turns_keep_their_wording(file, key):
    """A de/en turn reads its own catalogue and is told that catalogue's language --
    the text the fixed word used to say."""
    pm = _pm("de")
    assert "auf Deutsch" in pm.get(file, key, lang="de")
    assert "in English" in pm.get(file, key, lang="en")
    assert "Italienisch" not in pm.get(file, key, lang="de")


@pytest.mark.unit
def test_negative_control_an_unknown_code_keeps_the_served_language():
    assert answer_language_name("es", "de") == "Deutsch"
    assert answer_language_name("es", "en") == "English"
    assert "auf Deutsch" in _pm("de").get("agent", "agent_prompt", lang="es")


@pytest.mark.unit
def test_no_prompt_keeps_an_unfilled_placeholder():
    """Whatever a catalogue contains, get() never hands the placeholder on -- for any
    key, language and fallback."""
    pm = _pm("de")
    for file in pm.list_files():
        for lang in ("de", "en", "it", "fr"):
            names = set()
            for section in ("de", "en"):
                data = pm.get_all(file).get(section)
                if isinstance(data, dict):
                    names.update(k for k, v in data.items() if isinstance(v, str))
            for key in names:
                assert ANSWER_LANGUAGE_PLACEHOLDER not in pm.get(file, key, lang=lang), (file, key)


@pytest.mark.unit
def test_a_prompt_fetched_without_kwargs_keeps_its_literal_braces():
    """chat.system_prompt is fetched without kwargs and carries literal JSON in its
    examples; filling the placeholder must not run it through format_map."""
    text = _pm("de").get("chat", "system_prompt", lang="it")
    assert "'{\"intent\": \"homeassistant.turn_on\", ...}'" in text
    assert "auf Italienisch" in text
