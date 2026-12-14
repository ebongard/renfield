"""The proposal table is read in ONE place (#1753).

``kg_description_proposals`` holds text from private sources that nobody but the
source's owner may see. That holds only while no second module queries it: a
retrieval path, an admin listing, a notification count would each be a new
reader. This test walks the backend sources and fails when the table, its model
or its service turns up in a file that is not on the list below.

Crude on purpose. The feature flag (``kg_description_proposals_enabled``) is
not the table and is ignored.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import services.database as _db

pytestmark = pytest.mark.unit

_BACKEND = Path(_db.__file__).resolve().parents[1]

# The table / module name (not the flag), the model, the service.
_TABLE = re.compile(r"kg_description_proposals(?!_enabled)")
_MODEL = re.compile(r"KgDescriptionProposal(?!Service|sEnabled)\b")
_SERVICE = re.compile(r"KgDescriptionProposalService\b")

#: file -> why it may name the table / service at all.
ALLOWED: dict[str, str] = {
    "models/database.py": "the model",
    "services/kg_description_proposals.py": "the service -- the only reader and writer",
    "api/routes/knowledge_graph.py": "the three owner routes, through the service",
    "services/knowledge_graph_service.py": "capture in resolve_entity and the re-point in merge_entities",
    "services/scheduled_tasks/builtins.py": "the retention task, through the service",
    "alembic/versions/pc20261214b_kg_description_proposals.py": "the migration",
}
#: Only these two touch the ORM model itself; everyone else goes through the service.
MODEL_FILES = {"models/database.py", "services/kg_description_proposals.py"}


def _sources() -> dict[str, str]:
    return {
        str(path.relative_to(_BACKEND)): path.read_text(encoding="utf-8")
        for path in _BACKEND.rglob("*.py")
        if "__pycache__" not in path.parts and "satellite" not in path.parts
    }


def test_only_the_listed_files_name_the_table_or_its_service():
    hits = {
        rel for rel, source in _sources().items()
        if _TABLE.search(source) or _MODEL.search(source) or _SERVICE.search(source)
    }
    # Negative control: the scan does see the files it is supposed to see.
    assert hits >= set(ALLOWED), sorted(set(ALLOWED) - hits)
    assert hits == set(ALLOWED), f"new reader of the proposal table: {sorted(hits - set(ALLOWED))}"


def test_only_model_and_service_use_the_orm_class():
    hits = {rel for rel, source in _sources().items() if _MODEL.search(source)}
    assert hits == MODEL_FILES, sorted(hits ^ MODEL_FILES)


def test_the_patterns_tell_the_flag_from_the_table():
    assert not _TABLE.search("settings.kg_description_proposals_enabled")
    assert _TABLE.search("FROM kg_description_proposals p")
    assert _TABLE.search("from services.kg_description_proposals import x")
    assert not _MODEL.search("KgDescriptionProposalService(db)")
    assert _MODEL.search("select(KgDescriptionProposal)")


def test_the_service_emits_no_event_and_no_notification():
    """No count, no notification, no live event, nothing for the kiosk."""
    source = (_BACKEND / "services" / "kg_description_proposals.py").read_text(encoding="utf-8")
    for forbidden in ("notification", "user_events", "publish", "kiosk", "broadcast", "ops_alert"):
        assert forbidden not in source.lower(), forbidden


def test_the_log_lines_carry_ids_only():
    """Every log call of the service formats ids and kinds, never a text field."""
    import ast

    harmless = {"proposal_id", "entity.id", "entity_id", "owner_id", "user_id", "source.kind",
                "type(e).__name__"}
    tree = ast.parse((_BACKEND / "services" / "kg_description_proposals.py").read_text(encoding="utf-8"))
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name) and node.func.value.id == "logger"
    ]
    assert len(calls) >= 4, "the scan found no log calls -- it would pass on anything"
    for call in calls:
        assert isinstance(call.args[0], ast.Constant), "a log message is a constant, never an f-string"
        logged = {ast.unparse(arg) for arg in call.args[1:]}
        assert logged <= harmless, sorted(logged - harmless)
