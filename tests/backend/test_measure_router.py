"""`bin/measure-router.py --baseline-roles` compares two role configs. These
tests prove the scorer and the rental case file, not the model.

No model, no database. Addresses in the cases are invented.
"""
import importlib.util
import json
import sys
from collections import Counter
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit]

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "bin" / "measure-router.py"
_RENTAL_CASES = _ROOT / "bin" / "router-cases-rental.json"

_spec = importlib.util.spec_from_file_location("measure_router", _SCRIPT)
mr = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mr
_spec.loader.exec_module(mr)


def _hit(case, role):
    return mr._hit(case, role, peer_roles=set(), rule_role=None)


CASES = [
    {"task": "Stell die Nebenkostenabrechnung zusammen", "expect": "rental"},
    {"task": "Wie warm ist es im Wohnzimmer?", "expect": "smart_home"},
    {"task": "Was steht im Mietvertrag zur Wohnflaeche?", "expect": ["rental", "knowledge"]},
]


def test_expected_role_is_the_first_of_a_list():
    assert [mr.expected_role(c) for c in CASES] == ["rental", "smart_home", "rental"]


def test_per_role_totals_count_hits_and_plays_per_label():
    seen = {
        ("WITHOUT", 0): Counter({"documents": 3}),
        ("WITH", 0): Counter({"rental": 2, "documents": 1}),
        ("WITHOUT", 1): Counter({"smart_home": 3}),
        ("WITH", 1): Counter({"smart_home": 3}),
        ("WITHOUT", 2): Counter({"knowledge": 3}),
        ("WITH", 2): Counter({"rental": 3}),
    }
    totals = mr.per_role_totals(CASES, seen, ["WITHOUT", "WITH"], _hit)
    assert totals[("WITHOUT", "rental")] == [3, 6]
    assert totals[("WITH", "rental")] == [5, 6]
    assert totals[("WITHOUT", "smart_home")] == [3, 3]
    assert totals[("WITH", "smart_home")] == [3, 3]


def test_moved_to_wrong_names_only_cases_right_before_and_wrong_after():
    seen = {
        # was wrong, now right: an improvement, not a move
        ("WITHOUT", 0): Counter({"documents": 3}),
        ("WITH", 0): Counter({"rental": 3}),
        # was right, now pulled to the new role: the move this reports
        ("WITHOUT", 1): Counter({"smart_home": 3}),
        ("WITH", 1): Counter({"rental": 2, "smart_home": 1}),
        # right in both, by a different accepted role
        ("WITHOUT", 2): Counter({"knowledge": 3}),
        ("WITH", 2): Counter({"rental": 3}),
    }
    moved = mr.moved_to_wrong(CASES, seen, "WITHOUT", "WITH", _hit)
    assert [m["task"] for m in moved] == ["Wie warm ist es im Wohnzimmer?"]
    assert moved[0]["after"] == {"rental": 2, "smart_home": 1}


def test_rental_cases_name_only_roles_the_config_has():
    roles = set(yaml.safe_load((_ROOT / "config" / "agent_roles.yaml").read_text(encoding="utf-8"))["roles"])
    cases = json.loads(_RENTAL_CASES.read_text(encoding="utf-8"))
    named = {r for c in cases for r in (c["expect"] if isinstance(c["expect"], list) else [c["expect"]])}
    assert named <= roles


def test_rental_cases_hold_positives_and_look_alikes():
    cases = json.loads(_RENTAL_CASES.read_text(encoding="utf-8"))
    positives = [c for c in cases if mr.expected_role(c) == "rental"]
    look_alikes = [c for c in cases if "rental" not in (c["expect"] if isinstance(c["expect"], list) else [c["expect"]])]
    assert len(positives) >= 10 and len(look_alikes) >= 10
    assert {"smart_home", "documents"} <= {mr.expected_role(c) for c in look_alikes}
