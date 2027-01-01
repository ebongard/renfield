"""D3: a factual question whose answer is in neither the context nor a tool
result is searched, not answered from the model's own knowledge.

Measured 2026-12-23 (paired, same time window): "Wer hat 2024 den
Literaturnobelpreis bekommen?" -> "Was hat sie geschrieben?" was answered 0/5
from model memory (an invented Nobel lecture) although `web_search` was on
offer. With the rule 5/5, train +0.091 [0.026; 0.176], no area worse.
"""
from __future__ import annotations

import pytest

from services.prompt_manager import PromptManager

RULE = {"de": "beantwortest du NICHT aus eigenem Wissen", "en": "is NOT answered from your own knowledge"}
FOLLOW_UP = {"de": "NEUE Suche", "en": "NEW search"}
# Roles whose agent has a web search to call.
WITH_SEARCH = ("agent_prompt", "agent_prompt_research")


@pytest.mark.unit
@pytest.mark.parametrize("key", WITH_SEARCH)
@pytest.mark.parametrize("lang", ["de", "en"])
def test_roles_with_a_search_tool_carry_the_rule_in_the_closing_rules(key, lang):
    text = PromptManager(default_lang="de").get_all("agent")[lang][key]
    assert RULE[lang] in text and FOLLOW_UP[lang] in text
    # B2: rules far ahead of the end are overruled — it sits in the closing
    # rule block, behind the role's own rules.
    assert text.index(RULE[lang]) > len(text) // 2


@pytest.mark.unit
@pytest.mark.parametrize("lang", ["de", "en"])
def test_roles_without_a_search_tool_do_not_get_it(lang):
    text = PromptManager(default_lang="de").get_all("agent")[lang]["agent_prompt_smart_home"]
    assert RULE[lang] not in text
