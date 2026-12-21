"""
Circle-aware SQL filter helpers — Lane C consumer rewrite support.

Provides reusable WHERE-clause snippets that retrieval modules
(rag_retrieval, kg_retrieval, memory_retrieval) inject into their
search SQL to filter by circle access.

The access predicate for any source row (where `circle_tier_col` is the
denormalized tier column on the source table and `owner_col` is the user_id
column on the source table) is:

    asker owns row                                       -- own everything
    OR row.circle_tier == public_tier_index              -- public to anyone
    OR EXISTS (atom_explicit_grants for this asker)      -- per-resource grant
    OR EXISTS (kb_shares for the row's KB and this asker) -- documents only
    OR EXISTS (circle_memberships where asker.tier <= row.circle_tier)
                                                          -- tier reach

Implementation note (per PR #402 review BLOCKING #5 + the dimension-agnostic
generalization in PR #402): the SQL filter only handles the 'tier' dimension.
For multi-dimension policies (tenant + project), the SQL pre-filter widens
the candidate set; PolicyEvaluator.satisfies in CircleResolver does the
final per-row check Python-side. This keeps the SQL query plan simple at
v1 scale (households + Reva enterprise tier-only deployments) and pushes
the multi-dim complexity to per-result evaluation.

The PUBLIC_TIER_INDEX default of 4 matches the standard home ladder
(self/trusted/household/extended/public). Enterprise deployments with
different ladder shapes can pass an explicit value via the helpers.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from models.database import MIN_PEER_GRANTED_TIER, TIER_PUBLIC


@dataclass(frozen=True)
class PeerScope:
    """Where a federated request comes from and what it was granted.

    🛑 This object REPLACES the earlier `peer_scoped: bool`, and the difference
    is the whole fix (F-ID-3, BL-0135): a bare "yes, peer" left open WHICH
    peer -- so the filter reached for the asker's user id, which in the
    federated case came from `PeerUser.remote_user_id`. A FOREIGN number in a
    column whose foreign key points at the LOCAL `users.id`. On 2026-10-27
    that broke the key on one instance and silently bound the wrong person.

    It is now structurally impossible to filter peer-scoped without naming the
    peer: whoever sets `peer` supplies the OWNER AND the tier along with it.

    - `owner_id`: the local person who entered into this pairing
      (`peer_users.circle_owner_id`). 🛑 Without this binding the peer would see
      its tier under EVERY owner -- the fix would become a leak.
    - `tier`: the tier granted at pairing time (`peer_users.granted_tier`).
      The ladder runs against intuition: a SMALLER number grants MORE
      (`tier <= atom.circle_tier`), 4 is the narrowest.
    """

    owner_id: int
    tier: int

    def __post_init__(self) -> None:
        # Fail closed: a peer can never be granted "self" (tier 0) or a tier
        # off the ladder, whatever row or caller produced the number.
        if not (MIN_PEER_GRANTED_TIER <= int(self.tier) <= TIER_PUBLIC):
            raise ValueError(f"PeerScope: tier {self.tier} is not grantable to a peer")


def circles_filter_clause(
    *,
    table_alias: str,
    owner_col: str = "user_id",
    tier_col: str = "circle_tier",
    asker_param: str = "asker_id",
    public_tier_index: int = TIER_PUBLIC,
    source_table_value: str = "",
    owner_table_alias: str | None = None,
    source_id_expr: str | None = None,
    owner_atom_id_expr: str | None = None,
    kb_share_kb_id_expr: str | None = None,
    grant_guard_expr: str | None = None,
    permission_grant_atom_id_expr: str | None = None,
    peer: PeerScope | None = None,
) -> str:
    """
    Build a parameterized WHERE-clause snippet that enforces circle access.

    Returns a SQL fragment (without leading AND/WHERE) that callers append
    to their existing WHERE clause. The fragment uses two named parameters:
      :{asker_param}        the authenticated user's id (e.g., :asker_id)
      :{asker_param}_pub    the public tier index (auto-derived; bind via params)

    Example usage in a retrieval module:
        clause = circles_filter_clause(
            table_alias="e",
            source_table_value="kg_entities",
        )
        sql = f"SELECT ... FROM kg_entities e WHERE e.is_active AND ({clause})"
        params = {"asker_id": user_id, "asker_id_pub": TIER_PUBLIC, ...}

    Args:
        table_alias:       SQL alias of the source table in the outer query
                           (e.g., "e" for "kg_entities e", "dc" for chunks).
        owner_col:         column name that holds the atom owner's user id.
                           Default "user_id". Resolved against `owner_table_alias`
                           if provided, otherwise `table_alias`.
        tier_col:          denormalized circle_tier column on `table_alias`.
                           Default "circle_tier".
        asker_param:       SQL parameter name carrying the authenticated user's
                           id. Default "asker_id".
        public_tier_index: highest index in the ladder (atoms at this tier are
                           visible to anyone, paired or not). Default TIER_PUBLIC=4.
        source_table_value: literal source-table name used in the
                           atom_explicit_grants join (e.g., 'kg_entities').
                           Required when grants need to be checked; pass ""
                           to skip the explicit-grant subquery.
        owner_table_alias: SQL alias whose row carries the owner column when
                           that lives on a JOINed table (e.g., "kb" when
                           filtering document_chunks but ownership is on
                           knowledge_bases). Default: same as `table_alias`.
        source_id_expr:    SQL expression for the source-table row id used in
                           the explicit-grants join. Default: "{table_alias}.id".
                           Override when filtering through a JOIN where the
                           atom row's source_id matches a non-default column.
        owner_atom_id_expr: SQL expression yielding the atom_id whose
                           ``atoms.owner_user_id`` is an ALTERNATE owner source.
                           When set, the owner branch also matches if the asker
                           owns that atom. Needed for documents whose ownership
                           is normally read from ``kb.owner_id`` but whose KB is
                           NULL (global-RAG / null-KB rows) — there ``kb.owner_id``
                           is NULL so the owner can never reach their own content
                           via the KB-owner branch. The atom-owner fallback keeps
                           ownership intact for KB-less documents (CM-1 fix).
                           It applies ONLY where that owner column is NULL: a
                           KB that names an owner decides alone (#1469).
        kb_share_kb_id_expr: SQL expression yielding the row's knowledge-base
                           id (``d.knowledge_base_id``). When set, a row is also
                           visible if its KB is shared with the asker
                           (``kb_shares``) — evaluated at query time, so a share
                           covers documents added to the KB after it was made.
                           Documents only; a NULL KB never matches. Dropped for
                           federated queries like the grant branch.
        grant_guard_expr:  structural SQL condition ANDed into the explicit-grant
                           branch. For rows whose grant lives on ANOTHER atom
                           (contact points: the grant is on the entity) -- the
                           guard keeps a grant from reaching a row its owner
                           made more private than that atom. NEVER user input.
        permission_grant_atom_id_expr: SQL expression yielding the atom_id
                           whose ``atom_permission_grants`` open the row to
                           every ACTIVE user whose CURRENT role holds the
                           granted permission (#1850, ``d.atom_id`` for
                           documents and their facts). Evaluated per query
                           against ``users.role_id`` -> ``roles.permissions``,
                           so the grant follows the role: a user who loses the
                           permission loses the row with the same statement.
                           Dropped for federated queries like the grant branch.
        peer:              a `PeerScope` makes the query FEDERATED: the
                           "owner equality" and "explicit grant" branches drop
                           out, and the tier comes from the PAIRING instead of
                           a membership. What remains is provably
                           `(tier = public) OR (THIS owner AND the tier granted
                           to them)` -- independent of ``auth_enabled``.

                           🛑 Until 2026-10-27 this was a bare `peer_scoped:
                           bool`, and the tier came from an EXISTS on
                           `circle_memberships.member_user_id = :asker`. That
                           column held the REMOTE user id: in a household with
                           several accounts it bound the grant to the wrong
                           local person, and on an instance with fewer accounts
                           it broke the foreign key. The bool was also wired to
                           `enforce_circles`, which is why a LOCAL document
                           search ran peer-scoped too and lost the searcher's
                           own non-public hits.
                           The two meanings are now separate: `enforce_circles`
                           only suppresses the single-user shortcut, and `peer`
                           says that -- and which -- peer is asking.

                           🛑 In the peer case `:{asker_param}` is NOT created
                           at all any more -- there is no asking local person
                           there. `circles_filter_params` omits the binding; a
                           strict `text(clause).bindparams()` caller would
                           otherwise raise on the unused name.
    """
    owner_alias = owner_table_alias or table_alias
    sid_expr = source_id_expr or f"{table_alias}.id"

    # Owner sees all their own atoms (regardless of tier).
    owner_branch = f"{owner_alias}.{owner_col} = :{asker_param}"
    if owner_atom_id_expr:
        # Fall back to the atom owner ONLY where the structural owner column is
        # NULL (null-KB documents, an ownerless KB, a KB row that is gone). A
        # KB that names an owner decides alone: on a document moved across
        # owners before #1460 (atom owner A in B's KB) A used to read as owner
        # here while the per-document REST gate refused her -- two rules for
        # one document (#1469). `da` is local to this subquery — no clash
        # with the `a` alias used by the explicit-grant EXISTS below.
        owner_branch = (
            f"({owner_branch} "
            f"OR ({owner_alias}.{owner_col} IS NULL AND EXISTS ("
            f"  SELECT 1 FROM atoms da "
            f"  WHERE da.atom_id = {owner_atom_id_expr} "
            f"  AND da.owner_user_id = :{asker_param}"
            f")))"
        )

    # Public-tier atoms accessible to anyone (paired or not). Always present.
    parts = [
        f"{table_alias}.{tier_col} = :{asker_param}_pub",
    ]
    # Owner-equality branch — SUPPRESSED for federated (`peer`) queries:
    # the asker_id is a remote-controlled value that can equal the local owner id
    # (see `peer` in the docstring). A federated peer is never the local owner.
    if peer is None:
        parts.insert(0, owner_branch)

    if source_table_value and peer is None:
        # Per-resource explicit grant — MAX-permissive with tier check.
        # SUPPRESSED for federated queries: `granted_to_user_id = :asker` is the same
        # raw-equality collision class as the owner branch.
        # `source_table_value` flows through a bind param (`{asker_param}_src`)
        # so even if a future caller forwards user-supplied input, there's no
        # SQL injection sink. `owner_col`, `tier_col`, `sid_expr` remain
        # structural (identifier interpolation) — NEVER pass user input there.
        parts.append(
            f"EXISTS ("
            f"  SELECT 1 FROM atom_explicit_grants g "
            f"  JOIN atoms a ON a.atom_id = g.atom_id "
            f"  WHERE a.source_table = :{asker_param}_src "
            f"  AND a.source_id = ({sid_expr})::text "
            f"  AND g.granted_to_user_id = :{asker_param}"
            f")"
        )
        if grant_guard_expr:
            parts[-1] = f"({grant_guard_expr} AND {parts[-1]})"

    if permission_grant_atom_id_expr and peer is None:
        # Role-following grant (#1850). `pu`/`pr`/`pg` are local to the
        # subquery. `@>` on the role's permission list: ADMIN is implied by no
        # other permission (models/permissions.PERMISSION_HIERARCHY), so the
        # exact list membership IS `has_permission` for the granted value.
        parts.append(
            f"EXISTS ("
            f"  SELECT 1 FROM atom_permission_grants pg "
            f"  JOIN users pu ON pu.id = :{asker_param} AND pu.is_active "
            f"  JOIN roles pr ON pr.id = pu.role_id "
            f"  WHERE pg.atom_id = {permission_grant_atom_id_expr} "
            f"  AND CAST(pr.permissions AS jsonb) @> jsonb_build_array(pg.permission)"
            f")"
        )

    if kb_share_kb_id_expr and peer is None:
        # KB-level share (kb_shares PK (kb_id, user_id) — an index probe). Same
        # suppression as the grant branch: `user_id = :asker` is a raw equality.
        parts.append(
            f"EXISTS ("
            f"  SELECT 1 FROM kb_shares ks "
            f"  WHERE ks.kb_id = {kb_share_kb_id_expr} "
            f"  AND ks.user_id = :{asker_param}"
            f")"
        )

    if peer is not None:
        # 🛑 FEDERATED: the tier comes from the PAIRING, not from a membership.
        # Two conditions, and BOTH carry weight:
        #   - the row's owner must be the one who entered into this pairing.
        #     Without that the peer would see its tier under EVERY owner on
        #     the instance.
        #   - the granted tier has to reach the row. Smaller number = wider:
        #     `4 <= tier` reaches only public rows, `0 <= tier` reaches all.
        # The EXISTS on `circle_memberships` that used to stand here read the
        # REMOTE user id from a column with a foreign key onto the LOCAL
        # `users.id` -- see `peer` in the docstring.
        parts.append(
            f"({owner_alias}.{owner_col} = :{asker_param}_peer_owner"
            f" AND :{asker_param}_peer_tier <= {table_alias}.{tier_col})"
        )
    else:
        # Tier-membership check: asker is in owner's circles AND their tier
        # value is at-or-below the atom's tier (deeper-placed members can
        # reach atoms at their depth or wider).
        #
        # ``circle_memberships.value`` is JSON (int for dimension='tier', str for
        # dimension='tenant'/'project' — see CircleMembership model). PostgreSQL
        # cannot cast `json` directly to `integer` (raises CannotCoerceError);
        # the canonical idiom is to go through `text`. Filter on dimension='tier'
        # already guarantees the JSON value is a number, so `::text::int` always
        # parses cleanly here. SQLite is permissive about the direct cast which
        # is why the string-shape tests (run on SQLite) didn't catch this — the
        # production bug surfaced as 500 on /knowledge-graph against asyncpg.
        #
        # Alias for circle_memberships is "cm", NOT "m". A previous version used
        # "m", which silently shadowed the OUTER alias when callers pass
        # table_alias="m" (the default for conversation_memories_circles_filter).
        # In that case {owner_alias}.{owner_col} expands to "m.user_id" — and
        # inside this EXISTS scope, "m" resolves to circle_memberships, which
        # has no user_id column. The query fails with
        # "column m.user_id does not exist". Caught in prod 2026-05-12 in
        # the chat_handler memory-retrieval path.
        parts.append(
            f"EXISTS ("
            f"  SELECT 1 FROM circle_memberships cm "
            f"  WHERE cm.circle_owner_id = {owner_alias}.{owner_col} "
            f"  AND cm.member_user_id = :{asker_param} "
            f"  AND cm.dimension = 'tier' "
            f"  AND (cm.value::text)::int <= {table_alias}.{tier_col}"
            f")"
        )

    return "(" + " OR ".join(parts) + ")"


def circles_filter_params(
    asker_id: int,
    *,
    asker_param: str = "asker_id",
    public_tier_index: int = TIER_PUBLIC,
    source_table_value: str = "",
    peer: PeerScope | None = None,
) -> dict[str, Any]:
    """
    Build the parameter dict to bind alongside the clause from circles_filter_clause.

    Caller merges this with their other query parameters:
        params = {**other_params, **circles_filter_params(asker_id=user_id)}

    When `source_table_value` is set, also emits `{asker_param}_src` — the
    bind that the explicit-grants EXISTS subquery reads. Safe to pass
    user-supplied strings here (bind param, not interpolated).
    """
    if peer is not None:
        # 🛑 In the federated case there is NO asking local person -- so
        # `{asker_param}` is not created at all. Supplied anyway it would be an
        # unused binding, and a strict `text(clause).bindparams()` caller
        # (kg_retrieval._resolve_entity_names) raises on it. The same goes for
        # `_src`: the grant branch drops out.
        return {
            f"{asker_param}_pub": public_tier_index,
            f"{asker_param}_peer_owner": peer.owner_id,
            f"{asker_param}_peer_tier": peer.tier,
        }
    params = {
        asker_param: asker_id,
        f"{asker_param}_pub": public_tier_index,
    }
    if source_table_value:
        params[f"{asker_param}_src"] = source_table_value
    return params


# =============================================================================
# Convenience wrappers per source table (most callers want these)
# =============================================================================


def kg_entities_circles_filter(
    asker_id: int, alias: str = "e", *, peer: PeerScope | None = None
) -> tuple[str, dict[str, Any]]:
    """Returns (clause, params) for circle-filtering kg_entities.

    ``peer`` (federation): drop the owner + explicit-grant branches, tier from the pairing —
    see ``circles_filter_clause``.
    """
    src = "kg_entities"
    clause = circles_filter_clause(table_alias=alias, source_table_value=src, peer=peer)
    # The federated case drops the grant branch (and with it `_src`) AND the
    # asker id -- otherwise a strict `text(clause).bindparams()` caller would
    # raise on the unused name.
    return clause, circles_filter_params(
        asker_id, source_table_value=("" if peer is not None else src), peer=peer
    )


def kg_relations_circles_filter(
    asker_id: int, alias: str = "r", *, peer: PeerScope | None = None
) -> tuple[str, dict[str, Any]]:
    """Returns (clause, params) for circle-filtering kg_relations.

    ``peer`` (federation): drop the owner + explicit-grant branches, tier from the pairing.
    """
    src = "kg_relations"
    clause = circles_filter_clause(table_alias=alias, source_table_value=src, peer=peer)
    # The federated case drops the grant branch (and with it `_src`) AND the
    # asker id -- otherwise a strict `text(clause).bindparams()` caller would
    # raise on the unused name.
    return clause, circles_filter_params(
        asker_id, source_table_value=("" if peer is not None else src), peer=peer
    )


def contact_points_circles_filter(
    asker_id: int, alias: str = "cp", *, peer: PeerScope | None = None
) -> tuple[str, dict[str, Any]]:
    """Returns (clause, params) for circle-filtering kg_entity_contact_points (#1240).

    Owner and tier come from the contact point itself (``cp.user_id`` /
    ``cp.circle_tier`` = LEAST(entity, source)). A contact point has no atom of its
    own: explicit grants act on its ENTITY (``source_table='kg_entities'``,
    ``source_id = cp.entity_id``). Callers must ALSO apply
    :func:`kg_entities_circles_filter` to the joined entity -- a value is never
    reachable through an entity the asker cannot see.

    A grant on the entity reaches only values at least as open as the entity
    (``source_tier >= entity tier``): a number the owner made MORE private than
    its person stays out of a grantee's reach (review F1).
    """
    src = "kg_entities"
    clause = circles_filter_clause(
        table_alias=alias, source_table_value=src,
        source_id_expr=f"{alias}.entity_id", peer=peer,
        grant_guard_expr=(
            f"{alias}.source_tier >= (SELECT ge.circle_tier FROM kg_entities ge"
            f" WHERE ge.id = {alias}.entity_id)"
        ),
    )
    return clause, circles_filter_params(
        asker_id, source_table_value=("" if peer is not None else src), peer=peer
    )


def conversation_memories_circles_filter(
    asker_id: int, alias: str = "m", *, peer: PeerScope | None = None
) -> tuple[str, dict[str, Any]]:
    """Returns (clause, params) for circle-filtering conversation_memories.

    ``peer`` (federation): drop the owner + explicit-grant branches, tier from the pairing.
    """
    src = "conversation_memories"
    clause = circles_filter_clause(table_alias=alias, source_table_value=src, peer=peer)
    # The federated case drops the grant branch (and with it `_src`) AND the
    # asker id -- otherwise a strict `text(clause).bindparams()` caller would
    # raise on the unused name.
    return clause, circles_filter_params(
        asker_id, source_table_value=("" if peer is not None else src), peer=peer
    )


def notes_circles_filter(
    asker_id: int, alias: str = "n", *, peer: PeerScope | None = None
) -> tuple[str, dict[str, Any]]:
    """Returns (clause, params) for circle-filtering the ``notes`` table (Phase 4B).

    Directly owned (``owner_user_id``, unlike the default ``user_id``); a note is
    a first-class atom, so the standard 4-branch filter applies. ``peer``
    (federation): drop the owner + explicit-grant branches.
    """
    src = "notes"
    clause = circles_filter_clause(
        table_alias=alias, owner_col="owner_user_id",
        source_table_value=src, peer=peer,
    )
    return clause, circles_filter_params(
        asker_id, source_table_value=("" if peer is not None else src), peer=peer
    )


def document_chunks_circles_filter(
    asker_id: int,
    *,
    chunk_alias: str = "dc",
    doc_alias: str = "d",
    kb_alias: str = "kb",
    peer: PeerScope | None = None,
) -> tuple[str, dict[str, Any]]:
    """
    Returns (clause, params) for circle-filtering document_chunks.

    ``peer`` (federation): drop the owner + explicit-grant branches, tier from the pairing —
    see ``circles_filter_clause``.

    Post-atoms-per-document (pc20260423): the access-control unit is the
    parent Document. ``atom_explicit_grants`` hang on ``atoms`` rows with
    ``source_table='documents'``, so the explicit-grant EXISTS check must
    match against ``d.id`` (not ``dc.id``). Tier stays on ``dc.circle_tier``
    (denormalized mirror of ``d.circle_tier``) for the hot-path similarity
    filter. Ownership comes from ``kb.owner_id`` (documents inherit from KB
    owner) WITH a fallback to the document's atom owner: null-KB / global-RAG
    documents have no ``knowledge_bases`` row, so ``kb.owner_id`` is NULL and
    the owner could otherwise never reach their own content via ownership
    (CM-1 fix — uses ``d.atom_id``). A KB-level share (``kb_shares``) is a
    fifth branch on ``d.knowledge_base_id``, so it covers documents added to
    the KB later. Callers MUST join knowledge_bases under
    ``kb_alias`` (LEFT JOIN, so null-KB docs survive) AND documents under
    ``doc_alias``.

    Example:
        clause, params = document_chunks_circles_filter(asker_id=42)
        sql = '''
            SELECT ... FROM document_chunks dc
            JOIN documents d ON dc.document_id = d.id
            LEFT JOIN knowledge_bases kb ON d.knowledge_base_id = kb.id
            WHERE ... AND ({clause})
        '''
    """
    src = "documents"
    clause = circles_filter_clause(
        table_alias=chunk_alias,
        owner_col="owner_id",
        tier_col="circle_tier",
        source_table_value=src,
        owner_table_alias=kb_alias,
        source_id_expr=f"{doc_alias}.id",
        owner_atom_id_expr=f"{doc_alias}.atom_id",
        kb_share_kb_id_expr=f"{doc_alias}.knowledge_base_id",
        permission_grant_atom_id_expr=f"{doc_alias}.atom_id",
        peer=peer,
    )
    # The federated case drops the grant branch (and with it `_src`) AND the
    # asker id -- otherwise a strict `text(clause).bindparams()` caller would
    # raise on the unused name.
    return clause, circles_filter_params(
        asker_id, source_table_value=("" if peer is not None else src), peer=peer
    )


def documents_circles_filter(
    asker_id: int,
    *,
    doc_alias: str = "d",
    kb_alias: str = "kb",
    peer: PeerScope | None = None,
) -> tuple[str, dict[str, Any]]:
    """Returns (clause, params) for circle-filtering ``documents`` themselves.

    The same branches as :func:`document_chunks_circles_filter`, with the tier
    read from ``d.circle_tier`` (which the chunks mirror). Used wherever a
    DOCUMENT, not a chunk, is the unit: the document-search gate, the title
    lookup for fact provenance and ``CircleResolver.can_access_atom`` for
    ``kb_document`` atoms -- so a document is reachable by exactly the rule its
    chunks are. Callers MUST LEFT JOIN knowledge_bases under ``kb_alias``.
    """
    return document_chunks_circles_filter(
        asker_id, chunk_alias=doc_alias, doc_alias=doc_alias, kb_alias=kb_alias, peer=peer,
    )


def document_facts_circles_filter(
    asker_id: int,
    *,
    fact_alias: str = "df",
    doc_alias: str = "d",
    kb_alias: str = "kb",
    peer: PeerScope | None = None,
) -> tuple[str, dict[str, Any]]:
    """
    Returns (clause, params) for circle-filtering ``document_facts``.

    ``peer`` (federation): drop the owner + explicit-grant branches, tier from the pairing —
    see ``circles_filter_clause``.

    A Schicht A fact inherits the access policy of its parent Document — the
    same access unit as ``document_chunks``. ``atom_explicit_grants`` hang on
    the ``atoms`` row with ``source_table='documents'`` and ``source_id=d.id``;
    ownership comes from ``kb.owner_id`` with the null-KB atom-owner fallback
    (``d.atom_id`` → ``atoms.owner_user_id``, CM-1). Tier comes from the
    denormalized ``df.circle_tier`` (mirrored from the parent doc). Callers
    MUST join documents under ``doc_alias`` and LEFT JOIN knowledge_bases
    under ``kb_alias`` (LEFT so null-KB facts survive the join).

    Example:
        clause, params = document_facts_circles_filter(asker_id=42)
        sql = '''
            SELECT ... FROM document_facts df
            JOIN documents d ON df.document_id = d.id
            LEFT JOIN knowledge_bases kb ON d.knowledge_base_id = kb.id
            WHERE ... AND ({clause})
        '''
    """
    src = "documents"
    clause = circles_filter_clause(
        table_alias=fact_alias,
        owner_col="owner_id",
        tier_col="circle_tier",
        source_table_value=src,
        owner_table_alias=kb_alias,
        source_id_expr=f"{doc_alias}.id",
        owner_atom_id_expr=f"{doc_alias}.atom_id",
        kb_share_kb_id_expr=f"{doc_alias}.knowledge_base_id",
        permission_grant_atom_id_expr=f"{doc_alias}.atom_id",
        peer=peer,
    )
    # The federated case drops the grant branch (and with it `_src`) AND the
    # asker id -- otherwise a strict `text(clause).bindparams()` caller would
    # raise on the unused name.
    return clause, circles_filter_params(
        asker_id, source_table_value=("" if peer is not None else src), peer=peer
    )


def conversations_circles_filter(
    asker_id: int, alias: str = "c", *, peer: PeerScope | None = None
) -> tuple[str, dict[str, Any]]:
    """Returns (clause, params) for circle-filtering the ``conversations`` table.

    A conversation is a shared artifact (auth-on cutover §8.1): a room history
    on a satellite belongs to the DEVICE account at tier 2, so every member
    whose tier reaches it can read and continue the same thread instead of each
    one starting a context-less new conversation. Browser chats stay at tier 0
    and the owner raises individual ones.

    The owner column is the legacy ``user_id`` (not ``owner_user_id`` as on
    notes/meetings) — renaming it would touch every read path twice for no
    behavioural gain.
    """
    src = "conversations"
    clause = circles_filter_clause(
        table_alias=alias, owner_col="user_id",
        source_table_value=src, peer=peer,
    )
    return clause, circles_filter_params(
        asker_id, source_table_value=("" if peer is not None else src), peer=peer
    )


def meetings_circles_filter(
    asker_id: int, alias: str = "mt", *, peer: PeerScope | None = None
) -> tuple[str, dict[str, Any]]:
    """Returns (clause, params) for circle-filtering the ``meetings`` table.

    A meeting has carried ``circle_tier`` default 2 ("a meeting is a shared
    artifact") since it was introduced, while its read paths kept filtering on
    owner EQUALITY — so the tier said shared and the query said private. This
    wrapper is what makes the declared tier true.
    """
    src = "meetings"
    clause = circles_filter_clause(
        table_alias=alias, owner_col="owner_user_id",
        source_table_value=src, peer=peer,
    )
    return clause, circles_filter_params(
        asker_id, source_table_value=("" if peer is not None else src), peer=peer
    )
