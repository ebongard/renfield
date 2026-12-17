"""Pydantic schemas for Knowledge Graph API."""

from typing import Literal

from pydantic import BaseModel, Field


class CircleTierInfo(BaseModel):
    """One rung of the circle ladder."""
    tier: int           # 0..4 (self/trusted/household/extended/public)
    name: str           # canonical English label, e.g. "household"
    label: str          # Localized label (e.g., "Familie", "Household")
    description: str    # Localized description


class CircleTiersListResponse(BaseModel):
    """List of circle tiers (0..4) with localized labels."""
    tiers: list[CircleTierInfo]


class EntityCircleTierUpdate(BaseModel):
    """Update entity circle_tier (0..4)."""
    circle_tier: int = Field(ge=0, le=4)


class EntityResponse(BaseModel):
    id: int
    name: str
    entity_type: str
    description: str | None = None
    mention_count: int = 1
    first_seen_at: str = ""
    last_seen_at: str = ""
    circle_tier: int = 0  # 0=self, 1=trusted, 2=household, 3=extended, 4=public


class EntityUpdate(BaseModel):
    name: str | None = None
    entity_type: str | None = None
    description: str | None = None


class EntityBrief(BaseModel):
    id: int
    name: str
    entity_type: str


class RelationResponse(BaseModel):
    id: int
    subject: EntityBrief | None = None
    predicate: str
    object: EntityBrief | None = None
    confidence: float = 0.8
    created_at: str | None = None


class RelationCreate(BaseModel):
    """Create a new relation between two entities."""
    subject_id: int
    predicate: str
    object_id: int
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)


class RelationUpdate(BaseModel):
    """Update an existing relation."""
    predicate: str | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    subject_id: int | None = None
    object_id: int | None = None


class MergeEntitiesRequest(BaseModel):
    source_id: int
    target_id: int


class EntityListResponse(BaseModel):
    entities: list[EntityResponse]
    total: int
    page: int = 1
    size: int = 50


class RelationListResponse(BaseModel):
    relations: list[RelationResponse]
    total: int
    page: int = 1
    size: int = 50


class KGStatsResponse(BaseModel):
    entity_count: int = 0
    relation_count: int = 0
    entity_types: dict[str, int] = Field(default_factory=dict)


# =============================================================================
# Cleanup Schemas
# =============================================================================

class InvalidEntitySample(BaseModel):
    id: int
    name: str
    entity_type: str


class CleanupInvalidResponse(BaseModel):
    dry_run: bool
    total_scanned: int
    invalid_count: int
    orphaned_relations: int
    samples: list[InvalidEntitySample] = Field(default_factory=list)


class DuplicateEntityInfo(BaseModel):
    id: int
    name: str
    mention_count: int
    entity_type: str
    similarity: float | None = None


class DuplicateCluster(BaseModel):
    canonical: DuplicateEntityInfo
    duplicates: list[DuplicateEntityInfo]
    cluster_size: int
    entity_type: str
    # Two members' names differ only in a number (#1329); the merge refuses it.
    identifier_conflict: bool = False


class DuplicateClustersResponse(BaseModel):
    clusters: list[DuplicateCluster]
    total_clusters: int


class MergeDuplicatesResponse(BaseModel):
    dry_run: bool
    clusters_found: int
    entities_merged: int
    clusters_refused: int = 0
    # Pairs merge_entities skipped or failed on; the list is capped at 50.
    entities_skipped: int = 0
    skipped: list[dict] = Field(default_factory=list)
    clusters: list[dict] = Field(default_factory=list)


# --- Merge-proposal review queue (Structured Memory Phase 1, T5/D3) ---

class MergeProposalEntityBrief(BaseModel):
    """One side of a proposed merge, with the fields the owner needs to judge.

    The review queue is dominated by same-named entities whose descriptions are
    empty — which is precisely why the reconciler refuses to auto-merge them
    (a name match cannot tell two real things apart). The owner is in the same
    position unless the response carries what the embedding does not:
    ``description`` when there is one, how many edges the entity holds in the
    graph, and the window it was seen in. Those are the fields a person can
    actually decide on.
    """
    id: int
    name: str
    entity_type: str
    circle_tier: int = 0
    mention_count: int = 1
    surface_forms: list[str] = Field(default_factory=list)
    description: str | None = None
    relation_count: int = 0
    first_seen_at: str | None = None
    last_seen_at: str | None = None


class ClusterResolveRequest(BaseModel):
    """Resolve a whole name cluster in one decision.

    ``entity_ids`` names the cluster; only entities tied into it by a pending
    SAME-TIER proposal take part (cross-tier pairs change visibility and stay
    individually decidable). ``survivor_id`` is required for "merge".
    """
    entity_ids: list[int] = Field(min_length=2)
    decision: Literal["merge", "reject"]
    survivor_id: int | None = None


class ClusterResolveResponse(BaseModel):
    merged: int = 0
    approved: int = 0
    rejected: int = 0
    skipped_cross_tier: int = 0
    skipped_cross_type: int = 0
    skipped_unreachable: int = 0
    skipped_weak_edge: int = 0
    # Carried on the SUCCESS path too. The guard in the route only raises
    # while nothing has been written; were a refusal ever to write PARTIALLY,
    # its reason would otherwise fall off the table with no replacement -- a
    # 200 with no explanation, which is exactly the failure mode the codes were
    # built against.
    refusal_code: str | None = None
    notes: list[str] = Field(default_factory=list)


class MergeProposalResponse(BaseModel):
    id: int
    similarity: float
    reason: str            # cross_tier | cross_type | gray_zone | name_typo | name_identifier
    status: str            # pending | approved | rejected
    created_at: str = ""
    loser: MergeProposalEntityBrief
    winner: MergeProposalEntityBrief


class MergeProposalsListResponse(BaseModel):
    proposals: list[MergeProposalResponse]
    total: int


class ReconcilerRunResponse(BaseModel):
    candidates: int
    auto_merged: int
    proposed: int
    embedded_backfilled: int = 0
    # How many pairs the find-time guards ate. `candidates` counts survivors, so
    # a guard that is too greedy on this graph is otherwise invisible here.
    dropped_person_guard: int = 0
    dropped_cross_type: int = 0
    notes: list[str] = Field(default_factory=list)


class ApproveMergeRequest(BaseModel):
    # Optional owner override of which entity survives (D2 survivor toggle).
    # Must be one of the proposal's two entity ids; None = stored winner.
    winner_id: int | None = None


# --- Description proposals (#1753) --------------------------------------------

class DescriptionProposalEntity(BaseModel):
    id: int
    name: str
    entity_type: str
    circle_tier: int


class DescriptionProposalSource(BaseModel):
    kind: Literal["turn", "document"]
    # False = the caller can no longer read the source; only the kind is shown.
    readable: bool = False
    title: str | None = None
    date: str | None = None


class DescriptionProposalResponse(BaseModel):
    id: int
    entity: DescriptionProposalEntity
    proposed_description: str | None = None
    proposed_types: list[str] = Field(default_factory=list)
    source: DescriptionProposalSource
    created_at: str
    updated_at: str


class DescriptionProposalsListResponse(BaseModel):
    proposals: list[DescriptionProposalResponse]


class ApproveDescriptionProposalRequest(BaseModel):
    # Omitted = the proposed text as it stands; given = the owner's edited text.
    description: str | None = Field(default=None, max_length=4000)
    # Omitted = every proposed type; given = the subset to take over.
    types: list[str] | None = Field(default=None, max_length=32)


# --- Contact points (#1240) ---------------------------------------------------

ContactPointKind = Literal["phone", "mobile", "fax"]
ContactPointLabel = Literal["private", "work"]


class ContactPointCreate(BaseModel):
    kind: ContactPointKind
    value: str = Field(min_length=1, max_length=64)
    label: ContactPointLabel | None = None
    # Optional own tier; the value is never more visible than its entity anyway.
    circle_tier: int | None = Field(default=None, ge=0, le=4)


class ContactPointUpdate(BaseModel):
    label: ContactPointLabel | None = None
    circle_tier: int | None = Field(default=None, ge=0, le=4)


class ContactPointResponse(BaseModel):
    id: int
    entity_id: int
    kind: str
    label: str | None
    value: str
    normalized: str
    source_type: str
    circle_tier: int
    created_at: str


class ContactPointListResponse(BaseModel):
    contact_points: list[ContactPointResponse]
    # Whether the caller may add / change / remove values of this entity.
    editable: bool = False


class ContactPointLookupHit(BaseModel):
    entity_id: int
    entity_name: str
    entity_type: str
    contact_point: ContactPointResponse


class ContactPointLookupResponse(BaseModel):
    hits: list[ContactPointLookupHit]
