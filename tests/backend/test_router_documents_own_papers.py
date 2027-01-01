"""D21: the router description of `documents` names what the role IS (2026-12-24).

It listed mostly administration (scanning, indexing, filing status); "the
household's own papers" stood only in the area text of the preselect. Router
bench (`bin/measure-router.py --baseline-roles`, 25 catalog + control cases,
3 reps): 69 -> 72 of 75 on qwen3.6 AND on Qwen4, none moved to a wrong role
(e.g. "Welche Handwerkerrechnungen habe ich aus 2025?" general -> documents).
"""
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.backend]

ROLES = Path(__file__).resolve().parents[2] / "config" / "agent_roles.yaml"


@pytest.mark.parametrize(("lang", "words"), [
    ("de", ["EIGENEN Unterlagen des Haushalts", "Bedienungsanleitungen"]),
    ("en", ["OWN papers", "device manuals"]),
])
def test_the_documents_description_leads_with_the_own_papers(lang, words):
    roles = yaml.safe_load(ROLES.read_text(encoding="utf-8"))["roles"]
    head = roles["documents"]["description"][lang][:200]
    for word in words:
        assert word in head
