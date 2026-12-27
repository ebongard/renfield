"""
Agent Router — Classifies user messages into specialized agent roles.

Replaces the ComplexityDetector + ranked intent dual-path with a single
unified routing step. Every message goes through the router which assigns
exactly one role (e.g. smart_home, documents, conversation).

Each role defines:
- Which MCP servers are available (tool filtering)
- Which internal tools are available
- Maximum agent loop steps
- A role-specific prompt key
"""
import asyncio
import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Optional

import yaml
from loguru import logger

# 🛑 Imported, NOT copied. F2' recognises a peer by its TRANSPORT
# (`MCPManager.is_federation_server`), but the transport is only available
# where the manager is. Here there are only names: `connected_servers` is a
# list of strings and an intent is `mcp.peer_<id>.<tool>`. So match on the
# prefix -- but on the ONE definition `peer_mcp_registry` keeps for it, never
# on a literal.
from services.conversation_thread import answer_of, turn_header
from services.peer_mcp_registry import FEDERATION_SERVER_PREFIX, paired_instance_prompt_names
from services.tool_areas import set_tool_areas

# Anti-dashboard guard: ``my_dashboard`` is the personal-overview
# sub_intent. Messages that request a deliverable (status report,
# release details, explicit list/fetch) must NOT be mis-classified as
# my_dashboard just because those very words appear in the sub-intent's
# "NOT for" description clause — the keyword matcher can't parse
# negation. Shared across dispatch paths (Teams transport + web-chat
# hook) via _infer_sub_intent.
_ANTI_DASHBOARD = re.compile(
    r"\b(erstell\w*|bericht\w*|report\w*|status[\s-]*bericht|"
    r"details?\s+(?:zu|von|to|of)|suche\w*|alle\s+releases|"
    r"list(?:|e|en|s|ing)|zeig\s+mir\s+alle|schick\w*|"
    r"sende\w*|generate\w*|deliveri\w*)\b",
    re.IGNORECASE,
)

from services.prompt_manager import prompt_manager
from utils.config import settings
from utils.llm_client import (
    extract_response_content,
    get_classification_chat_kwargs,
    get_dedicated_client,
)
from utils.log_safety import logged_content
from utils.metrics import record_router_fallback

if TYPE_CHECKING:
    from services.mcp_client import MCPManager
    from services.ollama_service import OllamaService
    from services.reference_resolver import ResolvedMessage
    from services.semantic_router import SemanticRouter


# #1240: the router sentence that sends a phone-number question to the role
# carrying the tool -- appended only while CONTACT_POINTS_ENABLED is on. It also
# names internal.scan_document_contacts: a role that ever lists find_contact
# explicitly must list scan_document_contacts too, or the scan request lands on a
# role that filters the tool out (contact_lookup_role_name keys on find_contact).
CONTACT_LOOKUP_TOOL = "internal.find_contact"
CONTACT_LOOKUP_ROUTE = {
    "de": (
        "; AUCH gespeicherte TELEFON-, HANDY- und FAXNUMMERN einer Person oder Firma "
        "nachschlagen ('wie ist die Handynummer von ...', 'welche Telefonnummer hat die "
        "Praxis ...') und herausfinden, WEM eine Nummer gehoert ('wessen Nummer ist 0170 ...'); "
        "AUCH die eigenen Dokumente nach Telefon- und Faxnummern DURCHSUCHEN und die "
        "Kontaktdaten im Wissensgraphen ERGAENZEN ('durchsuche meine Dokumente nach "
        "Telefonnummern', 'ergaenze die Kontaktdaten aus den Dokumenten')"
    ),
    "en": (
        "; ALSO looking up stored PHONE, MOBILE and FAX NUMBERS of a person or company "
        "('what is Hans's mobile number', 'which phone number does the practice ... have') "
        "and finding out WHOSE a number is ('whose number is 0170 ...'); ALSO SCANNING "
        "one's own documents for phone and fax numbers and ADDING them to the contacts in "
        "the knowledge graph ('scan my documents for phone numbers')"
    ),
}


@dataclass
class AgentRole:
    """Definition of a specialized agent role."""
    name: str
    description: dict[str, str]  # lang -> description
    mcp_servers: list[str] | None = None  # None = all servers
    #: May this role query paired peers? The allowlist above CANNOT name
    #: them -- `peer_<id>` only comes into existence at pairing time, so the
    #: name is unknown when the configuration is written. Default: no.
    federation: bool = False
    internal_tools: list[str] | None = None  # None = all internal tools
    #: Tools without which this role is not offered to the router at all. For a
    #: role built around tools a plugin registers only conditionally (the rental
    #: draft tools exist only while the plugin is loaded AND its own flag is on):
    #: with one of them missing, the role is dropped at startup and routing is
    #: what it would be without the role. Opt-in, NOT inferred from
    #: `internal_tools` -- `reminders` lists `internal.phone_call`, which core
    #: registers only while outbound calls are on, and must stay available
    #: without it. None = no requirement.
    requires_tools: list[str] | None = None
    #: Short lang -> summary of what the role's tools are FOR, shown when an
    #: unscoped turn chooses its area first (services/tool_areas.py). None:
    #: the description is shown instead.
    area: dict[str, str] | None = None
    max_steps: int = 8
    prompt_key: str = "agent_prompt"
    has_agent_loop: bool = True  # False for conversation and knowledge roles
    model: str | None = None  # Per-role model override
    ollama_url: str | None = None  # Per-role Ollama URL override
    sub_intent: str | None = None  # Set per-classification (on returned copy)
    # Which layer decided, and its score where the layer has one (continuity
    # score, semantic similarity). Set per-classification on the returned copy;
    # read by the post_routing hook for the routing traces (#1524).
    route_layer: str | None = None
    route_confidence: float | None = None
    sub_intent_definitions: dict[str, dict[str, str]] | None = None  # From config
    utterances: list[str] | None = None  # Example utterances for semantic fast-path
    keyword_boost: list[str] | None = None  # Keywords that boost this role in semantic router
    # Opt-in Native Function Calling (OpenAI-style `tools=[]`) for this role.
    # Default False → ReAct (tool descriptions embedded in the prompt, model
    # emits JSON action) — the production path. When True AND the agent
    # client reports supports_native_tools, AgentService passes a tools
    # schema on every chat call and consumes `message.tool_calls` directly.
    # Benchmarks show current-generation models regress accuracy in NFC
    # mode (qwen3.5:27b 8/9 → 6/9, qwen3.6:35b 9/9 → 6/9); keep this flag
    # at False unless a specific role + model pairing benchmarks clean.
    native_function_calling: bool = False


# Pre-built fallback roles
CONVERSATION_ROLE = AgentRole(
    name="conversation",
    description={"de": "Konversation", "en": "Conversation"},
    has_agent_loop=False,
)

KNOWLEDGE_ROLE = AgentRole(
    name="knowledge",
    description={"de": "Wissensdatenbank", "en": "Knowledge base"},
    has_agent_loop=False,
)

GENERAL_ROLE = AgentRole(
    name="general",
    description={"de": "Allgemein", "en": "General"},
    mcp_servers=None,
    internal_tools=None,
    max_steps=12,
    prompt_key="agent_prompt",
)


def _parse_roles(config: dict) -> dict[str, AgentRole]:
    """Parse role definitions from YAML config into AgentRole objects."""
    roles = {}
    roles_config = config.get("roles", {})

    for name, role_data in roles_config.items():
        if not isinstance(role_data, dict):
            continue

        description = role_data.get("description", {})
        if isinstance(description, str):
            description = {"de": description, "en": description}

        # Roles without mcp_servers and without prompt_key are non-agent roles
        has_agent_loop = "prompt_key" in role_data

        # Parse sub_intent_definitions from config
        sub_intents_raw = role_data.get("sub_intents")
        if sub_intents_raw and isinstance(sub_intents_raw, dict):
            sub_intents = {}
            for si_name, si_val in sub_intents_raw.items():
                if isinstance(si_val, str):
                    sub_intents[si_name] = {"de": si_val, "en": si_val}
                elif isinstance(si_val, dict):
                    sub_intents[si_name] = si_val
            sub_intent_definitions = sub_intents if sub_intents else None
        else:
            sub_intent_definitions = None

        # Parse utterances for semantic router fast-path
        utterances_raw = role_data.get("utterances")
        utterances = [str(u) for u in utterances_raw if u] if isinstance(utterances_raw, list) else None

        # Parse keyword_boost for semantic router disambiguation
        kb_raw = role_data.get("keyword_boost")
        keyword_boost = [str(k) for k in kb_raw if k] if isinstance(kb_raw, list) else None

        area = role_data.get("area")
        if isinstance(area, str):
            area = {"de": area, "en": area}
        if not isinstance(area, dict) or not area:
            area = None

        rt_raw = role_data.get("requires_tools")
        requires_tools = [str(t) for t in rt_raw if t] if isinstance(rt_raw, list) else None

        role = AgentRole(
            name=name,
            description=description,
            mcp_servers=role_data.get("mcp_servers"),
            federation=bool(role_data.get("federation", False)),
            internal_tools=role_data.get("internal_tools"),
            requires_tools=requires_tools or None,
            area=area,
            max_steps=role_data.get("max_steps", 8),
            prompt_key=role_data.get("prompt_key", "agent_prompt"),
            has_agent_loop=has_agent_loop,
            model=role_data.get("model"),
            ollama_url=role_data.get("ollama_url"),
            sub_intent_definitions=sub_intent_definitions,
            utterances=utterances,
            keyword_boost=keyword_boost,
            native_function_calling=bool(role_data.get("native_function_calling", False)),
        )
        roles[name] = role

    return roles


def _filter_available_roles(
    roles: dict[str, AgentRole],
    connected_servers: list[str] | None = None,
) -> dict[str, AgentRole]:
    """Filter out roles whose required MCP servers aren't connected.

    Roles with mcp_servers=None (general) or no agent loop (conversation, knowledge)
    are always kept.
    """
    if connected_servers is None:
        return roles

    connected_set = set(connected_servers)
    filtered = {}

    for name, role in roles.items():
        if not role.has_agent_loop:
            # conversation, knowledge — always available
            filtered[name] = role
        elif role.mcp_servers is None or role.mcp_servers == []:
            # general or internal-only roles — always available
            filtered[name] = role
        else:
            # Check if at least one required server is connected
            # 🛑 A paired peer counts as available for a federation-capable
            # role. `connected_set` contains it (`peer_mcp_registry` sets
            # `connected=True` -- called "a lie -- there's no MCP session" in
            # its own comment, set precisely so it shows up here), but the
            # allowlist cannot name it. Without this a role whose real servers
            # are down while the peer is up would wrongly count as
            # unavailable.
            hat_peer = role.federation and any(
                n.startswith(FEDERATION_SERVER_PREFIX) for n in connected_set
            )
            if hat_peer or any(server in connected_set for server in role.mcp_servers):
                filtered[name] = role
            else:
                logger.debug(
                    f"Role '{name}' excluded: servers {role.mcp_servers} "
                    f"not in connected {connected_servers}"
                )

    return filtered


def _filter_roles_by_registered_tools(
    roles: dict[str, AgentRole],
    registered_tools: Iterable[str],
) -> dict[str, AgentRole]:
    """Drop every role whose `requires_tools` are not all registered.

    A role without `requires_tools` is kept whatever its `internal_tools` list
    names -- only a declared requirement can drop a role.
    """
    registered = set(registered_tools)
    filtered = {}
    for name, role in roles.items():
        missing = sorted(set(role.requires_tools or ()) - registered)
        if missing:
            logger.info(f"Role '{name}' not offered: required tools not registered {missing}")
            continue
        filtered[name] = role
    return filtered


def render_peer_rule(
    file: str, key: str, lang: str, *, role: str | None, names: list[str] | None,
) -> str:
    """A peer rule from the prompt catalog, ready to append to a role list.

    "" when no pairing is registered (`names is None`) or no role can reach
    one -- the caller's prompt then stays what it was. `<key>_named` is used
    when there are names to list, `<key>` otherwise. One renderer for the
    router and the cross-MCP planner, so both quote a name the same way.
    """
    if names is None or role is None:
        return ""
    if names:
        rule = prompt_manager.get(
            file, f"{key}_named", lang=lang, role=role,
            instances=", ".join(f"„{name}“" for name in names),
        )
    else:
        rule = prompt_manager.get(file, key, lang=lang, role=role)
    rule = rule.strip()
    return f"\n\n{rule}" if rule else ""


class AgentRouter:
    """Routes user messages to specialized agent roles via LLM classification."""

    def __init__(
        self,
        roles_config: dict,
        mcp_manager: Optional["MCPManager"] = None,
        classify_timeout: float = 30.0,
    ):
        all_roles = _parse_roles(roles_config)
        self.classify_timeout = classify_timeout

        # Get connected MCP servers
        connected_servers = None
        if mcp_manager:
            connected_servers = mcp_manager.get_connected_server_names()

        self.roles = _filter_available_roles(all_roles, connected_servers)
        set_tool_areas(self.roles)
        # Kept for the pairings alone: they come and go while the process
        # runs, so `_peer_rule` asks on every turn instead of at start-up.
        self._mcp_manager = mcp_manager
        self._semantic_router = None
        logger.info(
            f"AgentRouter initialized: {len(self.roles)} roles available "
            f"({', '.join(sorted(self.roles.keys()))})"
        )

    def restrict_to_registered_tools(self, registered_tools: Iterable[str]) -> list[str]:
        """Drop the roles whose `requires_tools` are not all registered.

        Called once at startup AFTER the plugins have registered their
        `register_tools` hooks (the router itself is built before that, see
        `api.lifecycle`). Returns the dropped role names, sorted.
        """
        kept = _filter_roles_by_registered_tools(self.roles, registered_tools)
        dropped = sorted(set(self.roles) - set(kept))
        self.roles = kept
        set_tool_areas(self.roles)
        return dropped

    def set_semantic_router(self, router: "SemanticRouter") -> None:
        """Attach a semantic router for embedding-based fast classification."""
        self._semantic_router = router

    def get_role(self, name: str) -> AgentRole:
        """Get a role by name, falling back to general."""
        return self.roles.get(name, GENERAL_ROLE)

    def role_for_intent(self, intent: str | None) -> str | None:
        """Map an intent / tool string to the agent role that owns it.

        Backs the chat "Korrigieren & neu beantworten" affordance: the user
        corrects a mis-classified intent and we re-run the turn forcing the
        right role (reusing the `role_hint` Layer-0 path). The mapping lives
        here because `agent_roles.yaml` (ConfigMap-served) is the single source
        of truth for which role owns which server/tool — the frontend must not
        duplicate it.

        Recognises the strings the intent-correction dropdown produces:
        - ``mcp.<server>.<tool>`` -> role whose ``mcp_servers`` contains <server>
        - ``internal.<x>``        -> role whose ``internal_tools`` lists it
        - ``knowledge.*``         -> ``documents`` (holds ``internal.knowledge_search``)
        - ``general.*`` / ``conversation`` -> ``general``
        - a bare role name        -> itself

        Returns None when nothing matches — the caller then falls back to normal
        routing (no forced role), so a stale/unknown correction degrades safely.
        """
        if not intent:
            return None
        # Already a role key (future-proofing / direct role corrections).
        if intent in self.roles:
            return intent

        # When several roles share a server/tool (e.g. a broad `routine`
        # catch-all also lists `jellyfin`), prefer the MOST SPECIFIC role —
        # the one with the fewest servers/tools — so the catch-all never
        # shadows the specialized role. Ties break on name for determinism;
        # independent of YAML/dict ordering.
        if intent.startswith("mcp."):
            parts = intent.split(".")
            if len(parts) >= 2:
                server = parts[1]
                candidates = [
                    (name, role) for name, role in self.roles.items()
                    if role.mcp_servers and server in role.mcp_servers
                ]
                # 🛑 PRE-EXISTING defect, found by the architecture review on
                # 2026-10-29: for an `mcp.peer_<id>.*` intent this list NEVER
                # found a role. The allowlist cannot name the peer, and
                # `general` carries `mcp_servers = None` -- falsy, so never a
                # candidate here, although it factually sees every tool. The
                # correction "that was a federation matter" therefore went
                # nowhere, and that holds independently of any filter form:
                # whoever repairs only the filter does not repair the
                # correction along with it.
                if not candidates and server.startswith(FEDERATION_SERVER_PREFIX):
                    candidates = [
                        (name, role) for name, role in self.roles.items()
                        if role.federation
                    ]
                    if candidates:
                        # By name only, not by `len(mcp_servers)` like the
                        # branch below: the specificity rule there means "the
                        # narrowest allowlist wins", and a peer is in none of
                        # them. With several federation-capable roles the
                        # choice is therefore arbitrary but DETERMINISTIC --
                        # and not dependent on the order in the YAML.
                        candidates.sort(key=lambda nr: nr[0])
                        return candidates[0][0]
                    # No federation-capable role: falls through to `None`
                    # below, like every unknown intent.
                if not candidates:
                    return None
                candidates.sort(key=lambda nr: (len(nr[1].mcp_servers), nr[0]))
                return candidates[0][0]
            return None

        if intent.startswith("internal."):
            candidates = [
                (name, role) for name, role in self.roles.items()
                if role.internal_tools and intent in role.internal_tools
            ]
            if not candidates:
                return None
            candidates.sort(key=lambda nr: (len(nr[1].internal_tools), nr[0]))
            return candidates[0][0]

        if intent.startswith("knowledge."):
            return "documents" if "documents" in self.roles else None

        if intent.startswith("general.") or intent == "conversation":
            return "general" if "general" in self.roles else None

        return None

    def contact_lookup_role_name(self) -> str | None:
        """The role a phone-number question goes to while contact points are on (#1240).

        The role that can run ``internal.find_contact``: one that lists it
        explicitly wins (narrowest list first), else one that takes every tool
        (``internal_tools: null``). Sorted by name, so independent of the YAML order.
        """
        loops = [(n, r) for n, r in self.roles.items() if r.has_agent_loop]
        listed = sorted(
            (len(r.internal_tools), n) for n, r in loops
            if r.internal_tools and CONTACT_LOOKUP_TOOL in r.internal_tools
        )
        if listed:
            return listed[0][1]
        open_roles = sorted(n for n, r in loops if r.internal_tools is None)
        return open_roles[0] if open_roles else None

    def _build_role_descriptions(self, lang: str = "de") -> str:
        """Build compact role descriptions for the classification prompt.

        With ``CONTACT_POINTS_ENABLED`` the role that carries ``internal.find_contact``
        gets one more sentence (phone numbers of a person / company). Flag off =
        the prompt byte for byte as before: until then a number question goes where
        it always went, e.g. ``knowledge`` (numbers in documents).
        """
        contact_role = self.contact_lookup_role_name() if settings.contact_points_enabled else None
        lines = []
        for name, role in sorted(self.roles.items()):
            desc = role.description.get(lang, role.description.get("de", name))
            if name == contact_role:
                desc += CONTACT_LOOKUP_ROUTE.get(lang, CONTACT_LOOKUP_ROUTE["de"])
            lines.append(f"- {name}: {desc}")
            if role.sub_intent_definitions:
                for si_name, si_desc in role.sub_intent_definitions.items():
                    si_text = si_desc.get(lang, si_desc.get("de", si_name))
                    lines.append(f"  > {name}/{si_name}: {si_text}")
        return "\n".join(lines)

    def federation_role_name(self) -> str | None:
        """The role a question to a paired instance is sent to, or `None`.

        Taken from the configuration, never a literal: the first role (by
        name, so independent of the YAML order -- the same choice
        `role_for_intent` makes for a peer intent) that carries
        `federation: true`. Without one, a role that filters no servers at
        all (`mcp_servers: null`) sees the peer too.
        """
        loops = sorted(
            (name, role) for name, role in self.roles.items() if role.has_agent_loop
        )
        for name, role in loops:
            if role.federation:
                return name
        for name, role in loops:
            if role.mcp_servers is None:
                return name
        return None

    def _peer_rule(self, lang: str = "de") -> str:
        """The router's rule for a question addressed to a paired instance.

        "" unless a pairing is registered AND a role can reach it -- the
        prompt is then byte for byte what it was before this rule existed.

        🛑 Why a rule and not a role description: asking another instance is
        not a topic. Until 2026-11-15 only the description of `documents`
        could attract such a question, so "frag <Instanz>, welche Dokumente
        ..." was classified as `conversation` on the live household -- a role
        without tools, hence no pre-selection, no agent loop and no federated
        call. Whether a question reached the peer depended on what it was
        about.

        🛑 The instance names are text the FAR side chooses. They arrive here
        only through `paired_instance_prompt_names`: allow-listed, verified,
        and only when the operator opened the ROUTING prompts to them
        (`federation_peer_name_in_router_prompt_enabled`). Without names the
        rule still covers "frag <jemand>s Renfield" and "die andere Instanz".
        """
        return render_peer_rule(
            "router", "peer_rule", lang,
            role=self.federation_role_name(),
            names=paired_instance_prompt_names(getattr(self, "_mcp_manager", None)),
        )

    def settled_role(
        self,
        message: str,
        resolved: "ResolvedMessage | None",
        lang: str = "de",
        role_hint: str | None = None,
    ) -> AgentRole:
        """The role of a turn in the single loop: no model call, no embedding.

        A turn runs the unscoped role, and its pre-selection asks the model for
        the area. Two things settle the role before that question, because
        they are facts and not a classification: the role the user picked in
        the palette (or that a correction maps to), and an entity id in the
        message that belongs to one domain. Such a turn runs that role as it
        always did, with its tool scope and its sub-intent.

        The knowledge-base switch of the chat input does NOT settle a role:
        a forced knowledge-base turn reached no tool, so a command given with
        the switch on ran nothing. The switch is a request to the loop
        (`role_for_turn`, `AgentService.request_knowledge_base`).
        """
        settled: tuple[str, str] | None = None
        if role_hint and role_hint in self.roles:
            settled = (role_hint, "role_hint")
        elif (
            resolved and resolved.entity_matches and resolved.inferred_domain
            and resolved.inferred_domain in self.roles
        ):
            settled = (resolved.inferred_domain, "entity_id")
        if settled is None:
            return replace(self.get_role("general"), route_layer="single_loop")
        name, layer = settled
        role = self.roles[name]
        sub_intent = self._infer_sub_intent(
            message, role.sub_intent_definitions or {}, lang,
        ) if role.sub_intent_definitions else None
        logger.info(
            f"Settled role ({layer}): {logged_content(message, 60)} -> "
            f"'{name}{'/' + sub_intent if sub_intent else ''}'"
        )
        return replace(role, sub_intent=sub_intent, route_layer=layer)

    async def role_for_turn(
        self,
        message: str,
        resolved: "ResolvedMessage | None",
        *,
        lang: str = "de",
        role_hint: str | None = None,
        knowledge_requested: bool = False,
        conversation_history: list[dict] | None = None,
        known_context: str = "",
    ) -> tuple[AgentRole, list[str] | None]:
        """The role a chat turn runs, and the areas chosen for an open one.

        A settled turn (`settled_role`) asks nothing. Any other turn gets the
        ONE classification of the single loop, the area question. Exactly one
        area: the turn runs that area's role, so everything keyed on the role
        (tool scope, sub-intent, plugin tool filter, output gate, the role's
        model) applies as it always did. Two areas or none: the unscoped
        role, with the answer handed on so the agent does not ask again
        (`[]` = none, None = the question failed and the agent decides).
        """
        role = self.settled_role(message, resolved, lang=lang, role_hint=role_hint)
        if role.route_layer != "single_loop":
            return role, None
        from services.agent_service import choose_areas
        from utils.llm_client import default_agent_model, get_agent_client

        client, _ = get_agent_client(role.ollama_url, settings.agent_ollama_url)
        chosen = await choose_areas(
            message, client, role.model or default_agent_model(), lang,
            conversation_history, known_context,
        )
        if knowledge_requested:
            # The knowledge-base search is pinned into this turn's offer. It
            # belongs to one area only, so the turn keeps the unscoped role
            # and its whole registry; the chosen areas still narrow the offer.
            return role, chosen
        if chosen and len(chosen) == 1 and chosen[0] in self.roles:
            area_role = self.roles[chosen[0]]
            sub_intent = self._infer_sub_intent(
                message, area_role.sub_intent_definitions or {}, lang,
            ) if area_role.sub_intent_definitions else None
            return replace(area_role, sub_intent=sub_intent, route_layer="area"), None
        return role, chosen

    async def classify_with_context(
        self,
        message: str,
        resolved: "ResolvedMessage | None",
        ollama: "OllamaService",
        conversation_history: list[dict] | None = None,
        context_vars: dict | None = None,
        lang: str = "de",
        role_hint: str | None = None,
    ) -> AgentRole:
        """Context-aware classification with entity pre-routing and continuity.

        Multi-layer classification pipeline:
        - Layer 1: Entity ID routing (from resolved.entity_matches, confidence 0.9)
        - Layer 2: Continuity scoring (active domain + short message boost)
        - Layer 3: Semantic router (embedding similarity)
        - Layer 4: LLM fallback

        Args:
            message: The user's message
            resolved: ResolvedMessage from reference_resolver (or None)
            ollama: OllamaService for LLM calls
            conversation_history: Recent conversation history
            context_vars: Conversation state dict (may contain _active_domain)
            lang: Language for prompts

        Returns:
            The classified AgentRole
        """
        # Layer 0: explicit user role hint (command palette "switch role" action).
        # A soft preference — honored only if the role exists; unknown hints fall
        # through to normal classification. Sub-intent still inferred for the role.
        if role_hint and role_hint in self.roles:
            role = self.roles[role_hint]
            sub_intent = self._infer_sub_intent(
                message, role.sub_intent_definitions or {}, lang,
            ) if role.sub_intent_definitions else None
            logger.info(f"Router role-hint: {logged_content(message, 60)} -> '{role_hint}'")
            return replace(role, sub_intent=sub_intent, route_layer="role_hint")

        # Layer 1: Entity ID routing — highest confidence, instant
        if resolved and resolved.entity_matches and resolved.inferred_domain:
            domain = resolved.inferred_domain
            if domain in self.roles:
                role = self.roles[domain]
                ids = [m.id for m in resolved.entity_matches]
                sub_intent = self._infer_sub_intent(
                    message, role.sub_intent_definitions or {}, lang,
                ) if role.sub_intent_definitions else None
                logger.info(
                    f"Router entity-id: {logged_content(message, 60)} -> "
                    f"'{domain}"
                    f"{'/' + sub_intent if sub_intent else ''}' "
                    f"(entities={ids})"
                )
                return replace(role, sub_intent=sub_intent, route_layer="entity_id")

        # Layer 2: Scored continuity — accumulate signals, penalize domain switches
        # Ported from Reva's context_router.py::_layer_continuity (proven in production)
        if context_vars:
            active_domain = context_vars.get("_active_domain")
            if active_domain and active_domain in self.roles:
                score = 0.0
                signals = []
                msg_lower = message.lower().strip()
                words = set(msg_lower.split())

                # Signal 1: Anaphoric reference resolved (entity from resolver)
                if resolved and getattr(resolved, "context_hints", None) and resolved.inferred_domain:
                    score += 0.5
                    signals.append(f"anaphoric->{resolved.inferred_domain}")

                # Signal 2: Short message (shorter = more likely a follow-up)
                # Short alone is NOT enough — many new-topic queries are short
                # ("Was kannst du?", "Hallo", "Gibt es Incidents?")
                word_count = len(words)
                if word_count <= 3:
                    score += 0.2
                    signals.append(f"very_short ({word_count}w)")
                elif word_count <= 5:
                    score += 0.1
                    signals.append(f"short ({word_count}w)")

                # Signal 3: Continuation pattern (word-level, not substring)
                # These are strong follow-up indicators — boosted to 0.25
                # Strong continuation (clearly a follow-up)
                _STRONG_CONTINUATION = (
                    "und ", "also ", "plus ", "auch ", "ja ", "nein ",
                    "und?", "ja,", "nein,",
                    "details ", "mehr ", "davon ", "dazu ",
                    "darüber ", "genau ",
                )
                # Weak continuation (question about the same topic, likely follow-up)
                _WEAK_CONTINUATION = (
                    "wer ", "wie ", "was ", "welche ", "zeige ",
                    "show ", "who ", "what ", "which ",
                )
                if any(msg_lower.startswith(p) for p in _STRONG_CONTINUATION):
                    score += 0.25
                    signals.append("strong_continuation")
                elif any(msg_lower.startswith(p) for p in _WEAK_CONTINUATION):
                    score += 0.15
                    signals.append("weak_continuation")

                # Signal 4: Recent domain turns (capped lower to prevent over-sticking)
                domain_turns = int(context_vars.get("_active_domain_turns", "0") or "0")
                if domain_turns >= 1:
                    turn_boost = min(0.25, 0.10 + domain_turns * 0.05)
                    score += turn_boost
                    signals.append(f"domain_turns={domain_turns} (+{turn_boost:.2f})")

                # Negative signal: Domain-switch keywords for OTHER domains
                _DOMAIN_KEYWORDS: dict[str, set[str]] = {
                    "release": {"release", "releases", "deployment", "phase", "gate", "pipeline"},
                    "jira": {"jira", "issue", "issues", "bug", "bugs", "sprint", "backlog", "epic"},
                    "itsm": {"incident", "incidents", "störung", "change", "changes", "rfc", "itsm"},
                    "confluence": {"confluence", "wiki", "doku", "dokumentation", "page", "space"},
                }
                # Also include keyword_boost from role config
                for r_name, r_obj in self.roles.items():
                    kw_boost = getattr(r_obj, "keyword_boost", None)
                    if kw_boost:
                        _DOMAIN_KEYWORDS.setdefault(r_name, set()).update(
                            k.lower() for k in kw_boost
                        )

                other_kws: set[str] = set()
                current_kws: set[str] = set()
                for domain, kws in _DOMAIN_KEYWORDS.items():
                    if domain == active_domain:
                        current_kws.update(kws)
                    else:
                        other_kws.update(kws)
                switch_hits = words & (other_kws - current_kws)
                if switch_hits:
                    score -= 0.4
                    signals.append(f"domain_switch: {', '.join(switch_hits)} (-0.40)")

                score = max(0.0, min(1.0, score))

                if score >= 0.6:
                    role = self.roles[active_domain]
                    sub_intent = self._infer_sub_intent(
                        message, role.sub_intent_definitions or {}, lang,
                    ) if role.sub_intent_definitions else None
                    logger.info(
                        f"Router continuity: {logged_content(message, 60)} -> "
                        f"'{active_domain}"
                        f"{'/' + sub_intent if sub_intent else ''}' "
                        f"(score={score:.2f}: {', '.join(signals)})"
                    )
                    return replace(
                        role, sub_intent=sub_intent,
                        route_layer="continuity", route_confidence=score,
                    )
                elif signals:
                    logger.debug(
                        f"Router continuity below threshold: {logged_content(message, 60)} "
                        f"score={score:.2f} < 0.60: {', '.join(signals)}"
                    )

        # Layers 3+4: delegate to existing classify()
        return await self.classify(message, ollama, conversation_history, lang)

    async def classify(
        self,
        message: str,
        ollama: "OllamaService",
        conversation_history: list[dict] | None = None,
        lang: str = "de",
    ) -> AgentRole:
        """Classify a user message into one agent role.

        Uses a fast LLM call with a compact classification prompt.
        Falls back to 'general' on parse failure or timeout.

        Args:
            message: The user's message
            ollama: OllamaService for LLM calls
            conversation_history: Recent conversation history for context
            lang: Language for prompts

        Returns:
            The classified AgentRole
        """
        # Semantic fast path: try embedding-based classification first.
        # The router now also indexes sub_intent utterances, so a
        # deliverable-style sub_intent (``my_dashboard``, ``status_report``)
        # can win over the parent role and bypass the agent loop via the
        # sub-intent dispatch hook.
        if self._semantic_router:
            try:
                sem_role, sem_sub_intent, sem_sim = await self._semantic_router.classify(message)
                if sem_role and sem_role in self.roles:
                    role = self.roles[sem_role]
                    si_msg = f"/{sem_sub_intent}" if sem_sub_intent else ""
                    logger.info(
                        f"Router semantic fast-path: {logged_content(message, 60)} -> "
                        f"'{sem_role}{si_msg}' (sim={sem_sim:.3f})"
                    )
                    # Only propagate sub_intent when the parent role
                    # actually defines it — otherwise silently drop to
                    # avoid dispatching against a stale config.
                    keep_sub = bool(
                        sem_sub_intent and role.sub_intent_definitions
                        and sem_sub_intent in role.sub_intent_definitions
                    )
                    return replace(
                        role, sub_intent=sem_sub_intent if keep_sub else None,
                        route_layer="semantic", route_confidence=sem_sim,
                    )
            except Exception as e:
                logger.warning(f"Semantic router failed, falling back to LLM: {e}")

        # Build role descriptions for the prompt
        # The peer rule rides behind the categories, not in the template: with
        # no pairing it is "" and the prompt is unchanged to the byte.
        role_descriptions = self._build_role_descriptions(lang) + self._peer_rule(lang)

        # Build optional history context
        history_context = ""
        if conversation_history:
            recent = conversation_history[-3:]
            history_lines = []
            for msg in recent:
                role_label = "User" if msg.get("role") == "user" else "Assistant"
                # The answer the user read, not the tool data in front of it,
                # and which role/tools handled the turn (conversation_thread).
                header = turn_header(msg)
                if header:
                    role_label = f"{role_label} [{header}]"
                content = answer_of(msg)[:200]
                history_lines.append(f"  {role_label}: {content}")
            history_context = prompt_manager.get(
                "router", "history_context_template", lang=lang,
                history_lines="\n".join(history_lines)
            )

        # Build classification prompt
        classify_prompt = prompt_manager.get(
            "router", "classify_prompt", lang=lang,
            message=message,
            history_context=history_context,
            role_descriptions=role_descriptions,
        )

        # Get LLM options for router (fast, deterministic)
        llm_options = prompt_manager.get_config("router", "llm_options") or {
            "temperature": 0.0, "top_p": 0.1, "num_predict": 128, "num_ctx": 4096
        }

        # Choose model + client for router classification.
        # Priority: agent_router_model/url > agent_model/url > intent_model > default
        router_url = settings.agent_router_url or settings.agent_ollama_url
        router_model = settings.agent_router_model or settings.ollama_intent_model or settings.ollama_model
        if router_url:
            # An explicitly configured router endpoint (AGENT_ROUTER_URL,
            # falling back to AGENT_OLLAMA_URL) always wins. get_agent_client
            # would short-circuit to the OpenAI-compat endpoint whenever the
            # agent tier uses one, sending this small local router model to an
            # external API that validates model IDs (400) — the router must
            # keep classifying on its configured endpoint regardless of where
            # the agent lives. A llama-server URL (/v1) gets the OpenAI-compat
            # adapter (llm_client.client_for_endpoint), and llama-server
            # ignores the requested model name.
            client = get_dedicated_client(router_url, router_model)
        else:
            client = ollama.client

        try:
            logger.info(f"Router using model: {router_model}")
            # Option A: Disable thinking mode for classification tasks
            classification_kwargs = get_classification_chat_kwargs(router_model)
            raw_response = await asyncio.wait_for(
                client.chat(
                    model=router_model,
                    messages=[
                        {"role": "user", "content": classify_prompt},
                    ],
                    options=llm_options,
                    **classification_kwargs,
                ),
                timeout=self.classify_timeout,
            )
            # Option B: Failsafe for empty content with thinking
            response_text = extract_response_content(raw_response)
            logger.info(f"Router LLM raw response: {logged_content(response_text, 300)}")

            # Parse JSON response
            role_name, sub_intent = self._parse_classification(response_text)
            if role_name and role_name in self.roles:
                role = self.roles[role_name]
                # Validate sub_intent against role's defined sub_intents
                valid_sub = None
                if sub_intent and role.sub_intent_definitions:
                    # Strip "role/" prefix if LLM included it (e.g. "release/my_dashboard" → "my_dashboard")
                    clean_sub = sub_intent.split("/", 1)[-1] if "/" in sub_intent else sub_intent
                    if clean_sub in role.sub_intent_definitions:
                        valid_sub = clean_sub
                # Fallback: infer sub_intent from user message keywords
                # when LLM didn't return one (e.g. prose response)
                if not valid_sub and role.sub_intent_definitions:
                    valid_sub = self._infer_sub_intent(
                        message, role.sub_intent_definitions, lang
                    )
                result = replace(role, sub_intent=valid_sub, route_layer="llm")
                logger.info(
                    f"Router classified {logged_content(message, 60)} as '{role_name}'"
                    + (f" (sub_intent={valid_sub})" if valid_sub else "")
                )
                return result

            logger.warning(
                f"Router: invalid role '{role_name}' from LLM, "
                f"falling back to 'general'"
            )
            record_router_fallback("invalid_role")
            return self._fallback()

        except TimeoutError:
            logger.warning("Router: LLM timeout, falling back to 'general'")
            record_router_fallback("timeout")
            return self._fallback()
        except Exception as e:
            logger.error(f"Router classification failed: {e}")
            record_router_fallback("error")
            return self._fallback()

    def _fallback(self) -> AgentRole:
        """The general role, marked as the router's fallback (not a decision)."""
        return replace(self.get_role("general"), route_layer="fallback")

    @staticmethod
    def _infer_sub_intent(
        message: str,
        definitions: dict[str, dict[str, str]],
        lang: str = "de",
    ) -> str | None:
        """Infer sub_intent by matching user message words against description keywords.

        Called from (a) the LLM fallback path when the router returns
        prose instead of JSON, (b) the entity-id and continuity fast-
        paths to keep sub_intent hints across follow-ups. Returns the
        sub_intent name with the most keyword hits, or None.

        Guard: ``my_dashboard`` is a personal-dashboard intent; messages
        that clearly request a deliverable ("Statusbericht erstellen",
        "details zu Release X", "schicke den Bericht") are rejected for
        my_dashboard even if keywords superficially match — most of
        those words also appear in my_dashboard's "NOT for" description
        clause and would otherwise cause false positives.
        """
        msg_lower = message.lower()
        best_name: str | None = None
        best_hits = 0
        for si_name, si_desc in definitions.items():
            # Use the description in the user's language (fallback to de)
            desc_text = si_desc.get(lang, si_desc.get("de", ""))
            keywords = [k.strip().lower() for k in desc_text.split(",") if k.strip()]
            hits = sum(1 for kw in keywords if kw in msg_lower)
            if hits > best_hits:
                best_hits = hits
                best_name = si_name
        if best_name == "my_dashboard" and _ANTI_DASHBOARD.search(message):
            return None
        return best_name if best_hits > 0 else None

    def _parse_classification(self, response_text: str) -> tuple[str | None, str | None]:
        """Parse the role name and optional sub_intent from the LLM response."""
        import re

        text = response_text.strip()
        if not text:
            return None, None

        # Try direct JSON parse
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed.get("role"), parsed.get("sub_intent")
        except json.JSONDecodeError:
            pass

        # Try to find JSON in text
        match = re.search(r'\{[^}]*"role"\s*:\s*"([^"]+)"[^}]*\}', text)
        if match:
            si_match = re.search(r'"sub_intent"\s*:\s*"([^"]+)"', match.group(0))
            return match.group(1), (si_match.group(1) if si_match else None)

        # Last resort: look for a known role name in the text
        for role_name in self.roles:
            if role_name in text.lower():
                return role_name, None

        return None, None


def load_roles_config(config_path: str) -> dict:
    """Load agent roles configuration from YAML file.

    Supports environment variable substitution in values.

    Args:
        config_path: Path to agent_roles.yaml

    Returns:
        Parsed YAML config dict, or empty dict on error
    """
    try:
        with open(config_path, encoding="utf-8") as f:
            raw = f.read()

        # Substitute environment variables (same pattern as mcp_servers.yaml)
        import re
        def _env_sub(match):
            var_expr = match.group(1)
            if ":-" in var_expr:
                var_name, default = var_expr.split(":-", 1)
                return os.environ.get(var_name, default)
            return os.environ.get(var_expr, match.group(0))

        raw = re.sub(r'\$\{([^}]+)\}', _env_sub, raw)
        config = yaml.safe_load(raw)
        return config or {}
    except FileNotFoundError:
        logger.warning(f"Agent roles config not found: {config_path}")
        return {}
    except Exception as e:
        logger.error(f"Failed to load agent roles config: {e}")
        return {}
