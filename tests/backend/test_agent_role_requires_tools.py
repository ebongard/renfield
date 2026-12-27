"""A role that names `requires_tools` is offered only while those tools exist.

Plugin tools come and go with the plugin and its own flags (the rental draft
tools exist only while the plugin is loaded AND its RENTAL_AUTODRAFT_ENABLED is
on). A role built around such tools must not be offered to the router while
they are missing: otherwise a request lands on a role whose prompt describes a
procedure it has no tools for, and routing differs from an instance where the
role does not exist at all.

The check is opt-in per role (`requires_tools`), not inferred from
`internal_tools`: `reminders` lists `internal.phone_call`, which is registered
only while outbound calls are on — inferring "every listed tool must exist"
would drop `reminders` on every instance without telephony.
"""
import ast
import copy
import inspect
from pathlib import Path

import pytest

from services.agent_router import (
    AgentRouter,
    _filter_roles_by_registered_tools,
    _parse_roles,
    load_roles_config,
)

DRAFT_TOOLS = {
    "internal.rental_draft_open", "internal.rental_find_documents",
    "internal.rental_document_facts", "internal.rental_stage_item",
    "internal.rental_ask", "internal.rental_draft_status",
}
READING_TOOLS = {
    "internal.rental_overview", "internal.rental_statement_summary",
    "internal.rental_proposals", "internal.rental_issue_check",
}
CORE_TOOLS = {
    "internal.knowledge_search", "internal.render_table", "internal.render_list",
    "internal.create_reminder", "internal.list_reminders", "internal.cancel_reminder",
}

CONFIG = {
    "roles": {
        "reminders": {
            "description": {"de": "Erinnerungen", "en": "Reminders"},
            "mcp_servers": [],
            # phone_call is conditional in core -- NOT required.
            "internal_tools": [
                "internal.create_reminder", "internal.list_reminders",
                "internal.cancel_reminder", "internal.phone_call",
            ],
            "prompt_key": "agent_prompt",
        },
        "plugin_role": {
            "description": {"de": "Plugin", "en": "Plugin"},
            "mcp_servers": [],
            "internal_tools": ["internal.plugin_a", "internal.plugin_b", "internal.knowledge_search"],
            "requires_tools": ["internal.plugin_a", "internal.plugin_b"],
            "prompt_key": "agent_prompt",
        },
        "general": {
            "description": {"de": "Allgemein", "en": "General"},
            "mcp_servers": None,
            "internal_tools": None,
            "prompt_key": "agent_prompt",
        },
        "conversation": {
            "description": {"de": "Gespraech", "en": "Chat"},
            "mcp_servers": None,
            "has_agent_loop": False,
        },
    }
}


def _real_config() -> dict:
    config_file = next(
        (p / "config" / "agent_roles.yaml"
         for p in Path(__file__).resolve().parents
         if (p / "config" / "agent_roles.yaml").exists()),
        None,
    )
    if config_file is None:
        pytest.skip("config/agent_roles.yaml not present in this environment")
    return load_roles_config(str(config_file))


class TestParse:
    @pytest.mark.unit
    def test_requires_tools_is_parsed(self):
        roles = _parse_roles(CONFIG)
        assert roles["plugin_role"].requires_tools == ["internal.plugin_a", "internal.plugin_b"]

    @pytest.mark.unit
    def test_absent_requires_tools_is_none(self):
        roles = _parse_roles(CONFIG)
        assert roles["reminders"].requires_tools is None
        assert roles["general"].requires_tools is None


class TestFilter:
    @pytest.mark.unit
    def test_all_required_tools_registered_keeps_the_role(self):
        roles = _parse_roles(CONFIG)
        kept = _filter_roles_by_registered_tools(
            roles, CORE_TOOLS | {"internal.plugin_a", "internal.plugin_b"}
        )
        assert "plugin_role" in kept

    @pytest.mark.unit
    def test_one_required_tool_missing_drops_the_role(self):
        roles = _parse_roles(CONFIG)
        kept = _filter_roles_by_registered_tools(roles, CORE_TOOLS | {"internal.plugin_a"})
        assert "plugin_role" not in kept

    @pytest.mark.unit
    def test_roles_without_requires_tools_are_untouched(self):
        """`reminders` keeps its place although `internal.phone_call` is not
        registered -- only a declared requirement can drop a role."""
        roles = _parse_roles(CONFIG)
        kept = _filter_roles_by_registered_tools(roles, set())
        assert set(kept) == {"reminders", "general", "conversation"}


class TestRouter:
    @pytest.mark.unit
    def test_restrict_drops_the_role_and_falls_back_to_general(self):
        router = AgentRouter(copy.deepcopy(CONFIG))
        dropped = router.restrict_to_registered_tools(CORE_TOOLS)
        assert dropped == ["plugin_role"]
        assert "plugin_role" not in router.roles
        assert router.get_role("plugin_role").name == "general"
        assert "plugin_role" not in router._build_role_descriptions("de")

    @pytest.mark.unit
    def test_restrict_keeps_the_role_when_tools_exist(self):
        router = AgentRouter(copy.deepcopy(CONFIG))
        dropped = router.restrict_to_registered_tools(
            CORE_TOOLS | {"internal.plugin_a", "internal.plugin_b"}
        )
        assert dropped == []
        assert "plugin_role" in router.roles


class TestRealConfigRental:
    @pytest.mark.unit
    def test_rental_requires_exactly_the_draft_tools(self):
        roles = _parse_roles(_real_config())
        assert set(roles["rental"].requires_tools) == DRAFT_TOOLS
        assert set(roles["rental"].requires_tools) <= set(roles["rental"].internal_tools)

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "registered",
        [
            pytest.param(CORE_TOOLS, id="plugin_absent"),
            pytest.param(CORE_TOOLS | READING_TOOLS, id="plugin_loaded_autodraft_off"),
        ],
    )
    def test_without_draft_tools_routing_is_unchanged_from_main(self, registered):
        """Plugin absent or RENTAL_AUTODRAFT_ENABLED off: `rental` is not
        offered and the router prompt is byte for byte that of a config
        without the role (main)."""
        raw = _real_config()
        router = AgentRouter(copy.deepcopy(raw))
        router.restrict_to_registered_tools(registered)

        without = copy.deepcopy(raw)
        del without["roles"]["rental"]
        main_router = AgentRouter(without)

        assert "rental" not in router.roles
        assert set(router.roles) == set(main_router.roles)
        for lang in ("de", "en"):
            assert router._build_role_descriptions(lang) == main_router._build_role_descriptions(lang)

    @pytest.mark.unit
    def test_with_draft_tools_rental_is_offered(self):
        router = AgentRouter(copy.deepcopy(_real_config()))
        router.restrict_to_registered_tools(CORE_TOOLS | READING_TOOLS | DRAFT_TOOLS)
        assert "rental" in router.roles


class TestLifecycle:
    """The check runs at startup once the plugins have registered their hooks."""

    def _app(self, router):
        from types import SimpleNamespace

        return SimpleNamespace(state=SimpleNamespace(agent_router=router, mcp_manager=None))

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_plugin_tools_registered_keep_the_role(self):
        from api.lifecycle import _restrict_roles_to_registered_tools
        from services.agent_tools import ToolDefinition
        from utils.hooks import _hooks, register_hook

        original = list(_hooks.get("register_tools", []))
        try:
            async def _plugin(registry, **_kw):
                for name in ("internal.plugin_a", "internal.plugin_b"):
                    registry._tools[name] = ToolDefinition(name=name, description="x")

            _hooks["register_tools"] = []
            register_hook("register_tools", _plugin)
            router = AgentRouter(copy.deepcopy(CONFIG))
            await _restrict_roles_to_registered_tools(self._app(router))
            assert "plugin_role" in router.roles
        finally:
            _hooks["register_tools"] = original

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_plugin_tools_absent_drop_the_role(self):
        from api.lifecycle import _restrict_roles_to_registered_tools
        from utils.hooks import _hooks

        original = list(_hooks.get("register_tools", []))
        try:
            _hooks["register_tools"] = []
            router = AgentRouter(copy.deepcopy(CONFIG))
            await _restrict_roles_to_registered_tools(self._app(router))
            assert "plugin_role" not in router.roles
            assert "reminders" in router.roles
        finally:
            _hooks["register_tools"] = original

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_a_failing_registration_fails_closed(self):
        from api.lifecycle import _restrict_roles_to_registered_tools
        from utils.hooks import _hooks, register_hook

        original = list(_hooks.get("register_tools", []))
        try:
            async def _broken(**_kw):
                raise RuntimeError("plugin tool registration failed")

            _hooks["register_tools"] = []
            register_hook("register_tools", _broken)
            router = AgentRouter(copy.deepcopy(CONFIG))
            await _restrict_roles_to_registered_tools(self._app(router))
            assert "plugin_role" not in router.roles
            assert {"reminders", "general", "conversation"} <= set(router.roles)
        finally:
            _hooks["register_tools"] = original

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_no_router_is_a_no_op(self):
        from api.lifecycle import _restrict_roles_to_registered_tools

        await _restrict_roles_to_registered_tools(self._app(None))

    @pytest.mark.unit
    def test_lifespan_runs_the_check_after_the_plugins_are_loaded(self):
        """Plugins register their `register_tools` hook in `_load_plugin_module`,
        which runs AFTER `_init_agent_router` -- checking earlier would see no
        plugin tool and drop every plugin role."""
        import api.lifecycle as lifecycle

        tree = ast.parse(inspect.getsource(lifecycle.lifespan).lstrip())
        calls = sorted(
            (node.lineno, node.func.id)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in {
                "_init_agent_router", "_load_plugin_module",
                "_restrict_roles_to_registered_tools",
            }
        )
        assert [name for _, name in calls] == [
            "_init_agent_router", "_load_plugin_module", "_restrict_roles_to_registered_tools",
        ]


@pytest.mark.unit
@pytest.mark.parametrize("lang", ["de", "en"])
def test_calling_a_caller_back_belongs_to_the_role_with_the_call_list(lang):
    """The number to call back is only in the call list, which `reminders` holds.

    Routed to `presence` (the old wording sent every request about another
    person there) the agent has no call list and answered that it knows no
    number, or looked the pronoun up as a resident.
    """
    roles = _real_config()["roles"]
    assert "internal.list_calls" in roles["reminders"]["internal_tools"]
    assert "internal.list_calls" not in roles["presence"]["internal_tools"]
    wording = roles["reminders"]["description"][lang].lower()
    assert ("zurueckzurufen" if lang == "de" else "call a caller back") in wording


@pytest.mark.unit
def test_the_call_list_role_names_the_answering_machine_in_both_texts():
    """Router text and area summary both say where voicemail questions go.

    The area summary (what a turn without a router chooses from) named only
    "who called when"; "messages on the mailbox" then read as e-mail and went
    to `documents`. German says Anrufbeantworter; Mailbox stays as the second
    name the mobile carriers use.
    """
    role = _real_config()["roles"]["reminders"]
    assert "anrufbeantworter" in role["description"]["de"].lower()
    assert "mailbox" in role["description"]["de"].lower()
    assert "anrufbeantworter" in role["area"]["de"].lower()
    assert "voicemail" in role["area"]["en"].lower()


@pytest.mark.unit
@pytest.mark.parametrize("lang", ["de", "en"])
def test_the_presence_summary_says_a_call_to_myself_is_not_a_message(lang):
    """Where a turn chooses from the summaries, this line decides it (D41).

    A call to the user themself is not a message passed on. Without the line
    "call me and tell me ..." read as passing a message: measured on the area
    question of every training turn, Qwen4 49 -> 51 of 52, in each of four
    neighbouring variants; qwen3.6 52 -> 52.
    """
    presence = _real_config()["roles"]["presence"]["area"][lang]
    other, not_me = {
        "de": ("ANDEREN Person", "NICHT ein Anruf an mich selbst"),
        "en": ("ANOTHER person", "NOT a call to myself"),
    }[lang]
    assert other in presence and not_me in presence
