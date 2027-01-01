"""
Database models
"""
from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    FetchedValue,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship

from utils.config import settings

try:
    from pgvector.sqlalchemy import Vector
    PGVECTOR_AVAILABLE = True
except ImportError:
    # Fallback for tests without pgvector
    PGVECTOR_AVAILABLE = False
    Vector = None

Base = declarative_base()


def _utcnow():
    """Return current UTC time as naive datetime (DB compat, replaces deprecated utcnow)."""
    return datetime.now(UTC).replace(tzinfo=None)


class Conversation(Base):
    """Conversations / chat history"""
    __tablename__ = "conversations"

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(String, unique=True, index=True)
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    # Ownership (nullable for anonymous/legacy conversations)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    speaker_id = Column(Integer, ForeignKey("speakers.id", ondelete="SET NULL"), nullable=True, index=True)

    # Circles: a conversation is a SHARED artifact (auth-on cutover §8.1).
    # A kitchen is a multi-person room — A asks at the satellite, B follows up,
    # and that is ONE thread; owner equality would have left B with a
    # context-less new conversation and hidden the room history from everyone.
    # Room histories (satellite) belong to the DEVICE account at tier 2, browser
    # chats to their user at tier 0, raised per conversation by the owner.
    #
    # `atom_id` is NULLABLE, unlike notes: 207 of 210 rows here predate any
    # owner, and an atom needs one. A row gets its atom when it gets an owner —
    # at creation, or in the P2 backfill. An ownerless row is refused under
    # auth-on anyway, so it never needs the grant branch.
    atom_id = Column(
        String(36), ForeignKey("atoms.atom_id", ondelete="CASCADE"),
        nullable=True, index=True,
    )
    circle_tier = Column(Integer, nullable=False, default=0, server_default="0")

    # Optional business-instance Project scope (Phase 4A). SET NULL so deleting a
    # project de-scopes the chat rather than cascading it away. Lets a
    # conversation surface on the project's /projects/{id} timeline.
    project_id = Column(
        Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True
    )

    # Conversation state (survives history truncation)
    context_vars = Column(JSON, nullable=True)   # Pinned structured state (entities, focus)
    summary = Column(Text, nullable=True)         # LLM-generated summary of older messages

    # Chat branching (edit-and-fork, Phase 1). The tip of the ACTIVE branch —
    # the active conversation path is the recursive walk of Message.parent_message_id
    # UPWARD from this leaf (see ConversationService.active_path_message_ids). Always
    # maintained on every save_message (CTE-always-on, independent of the
    # CHAT_BRANCHING_ENABLED flag — the flag only gates the fork affordances/UI).
    # NULL = empty conversation. Plain Integer FK (constraint added post-create in the
    # migration to avoid the circular conversations<->messages create-order issue).
    # ON DELETE SET NULL: deleting a conversation cascade-deletes its messages
    # (Conversation.messages cascade="all, delete-orphan"), which would otherwise
    # leave this column dangling at the now-deleted leaf → FK violation / 500 on
    # Postgres (DELETE /api/chat/session/{id} + the cleanup loop). SET NULL clears
    # it as the messages go, so the conversation row deletes cleanly.
    # use_alter=True breaks the conversations<->messages FK cycle for
    # metadata.create_all (the sqlite test harness has no ALTER ADD CONSTRAINT,
    # so it omits this FK there — fine; prod's schema comes from the migration,
    # which adds it with ON DELETE SET NULL). Without this, create_all can't
    # sequence the cyclic constraints and even a NULL-leaf conversation INSERT
    # fails under PRAGMA foreign_keys=ON.
    active_leaf_message_id = Column(
        Integer,
        ForeignKey(
            "messages.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_conversations_active_leaf_message_id",
        ),
        nullable=True,
    )

    # Relationships
    messages = relationship(
        "Message",
        back_populates="conversation",
        cascade="all, delete-orphan",
        foreign_keys="Message.conversation_id",
    )
    user = relationship("User", back_populates="conversations", foreign_keys=[user_id])
    speaker = relationship("Speaker", foreign_keys=[speaker_id])


class DeletedConversationSession(Base):
    """Session ids of deleted conversations (#1485).

    The client mints the session id, so after a delete the browser that still
    holds it would recreate the conversation under the same id. A row here
    makes the chat boundary hand out a fresh id instead. Filled by a database
    trigger on ``conversations`` (``services/conversation_tombstones.py``), so
    every delete path counts, the FK cascade of an atom purge included. Holds
    the id and a timestamp only -- no owner, no content. The id is random when
    a browser minted it; a plugin transport may use an external identifier.
    Rows older than ``CONVERSATION_TOMBSTONE_RETENTION_DAYS`` are pruned by a
    built-in task; 0 (the default) keeps them forever (#1529).
    """

    __tablename__ = "deleted_conversation_sessions"

    session_id = Column(String, primary_key=True)
    # UTC without a zone, like `_utcnow`; the trigger writes it explicitly.
    # Indexed for the retention prune (`pc20261111_tombstone_idx`).
    deleted_at = Column(
        DateTime, nullable=False, server_default=sa_text("timezone('utc', now())"),
        index=True,
    )


class Message(Base):
    """Individual messages"""
    __tablename__ = "messages"

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    role = Column(String)  # 'user' or 'assistant'
    content = Column(Text)
    timestamp = Column(DateTime, default=_utcnow)
    message_metadata = Column(JSON, nullable=True)  # Renamed from 'metadata'

    # Chat branching (edit-and-fork, Phase 1). Self-FK to the message that
    # immediately PRECEDES this one on its branch (NULL = the conversation root).
    # The active branch is reconstructed by walking this pointer upward from
    # Conversation.active_leaf_message_id (recursive CTE). A FORK inserts a NEW
    # message sharing the same parent as the one it replaces (a sibling), so the
    # original turn is preserved (Phase 2's switcher can resurrect it). Always
    # maintained on every save (CTE-always-on); the CHAT_BRANCHING_ENABLED flag
    # only gates the fork affordances/UI, not this column or the active-path query.
    # ON DELETE CASCADE: deleting a parent prunes its whole subtree.
    parent_message_id = Column(
        Integer,
        ForeignKey("messages.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    # Full-text search vector for chat message search (roadmap item 3). Post-
    # pc20260617 this is a Postgres GENERATED STORED column that unions
    # to_tsvector across all FTS_LANGUAGES (DE/EN/FR/IT/ES/NL) over `content`.
    # READ-ONLY from the app: Postgres rejects any INSERT/UPDATE that supplies a
    # value. The FetchedValue() marker keeps the column out of ORM
    # INSERTs/UPDATEs (same pattern as DocumentChunk / ConversationMemory /
    # DocumentFact) so the message write sites in conversation_service /
    # api/routes/chat.py work unchanged against the GENERATED schema. Sqlite
    # test runs get a plain nullable column; the GENERATED DDL lives only in the
    # migration. Search is scoped by conversation OWNERSHIP (messages are not
    # atoms), NOT through circle_sql — see ConversationService.search_messages.
    search_vector = Column(TSVECTOR, FetchedValue(), nullable=True)

    # Relationships
    # Explicit foreign_keys: two FK paths now exist between conversations and
    # messages (Message.conversation_id → conversations.id AND
    # Conversation.active_leaf_message_id → messages.id), so pin the join column
    # for this relationship to avoid AmbiguousForeignKeysError at mapper config.
    conversation = relationship(
        "Conversation",
        back_populates="messages",
        foreign_keys=[conversation_id],
    )

class Task(Base):
    """Tasks"""
    __tablename__ = "tasks"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String)
    description = Column(Text, nullable=True)
    task_type = Column(String)  # 'homeassistant', 'n8n', 'research', 'camera'
    status = Column(String, default="pending")  # pending, running, completed, failed
    priority = Column(Integer, default=0)
    parameters = Column(JSON)
    result = Column(JSON, nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_utcnow)
    completed_at = Column(DateTime, nullable=True)
    created_by = Column(String, nullable=True)

# --- Speaker Recognition Models ---

class Speaker(Base):
    """A registered speaker for speaker recognition"""
    __tablename__ = "speakers"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)       # "Max Mustermann"
    alias = Column(String(50), unique=True, index=True)  # "max" (for addressing)
    is_admin = Column(Boolean, default=False)        # admin permission (legacy, use User.role)
    # True = a deliberately enrolled reference profile (guided, quality-gated,
    # user-linked); False = ambient auto-enrolled "Unbekannter" (migration
    # pc20260706). See docs/design/speaker-enrollment-redesign.md.
    enrolled = Column(Boolean, nullable=False, default=False, server_default="false")
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    # Relationships. The FK-column ON DELETE rules (migration pc20260705) are the
    # authoritative cleanup for the bulk-SQL delete/merge paths + referential
    # integrity; the ORM cascade here still handles any ORM ``db.delete(speaker)``
    # caller (and the sqlite test harness, which doesn't enforce DB-level ON
    # DELETE). NOT passive_deletes — that would defer to the DB cascade, which
    # sqlite ignores, orphaning embeddings in the model tests.
    embeddings = relationship(
        "SpeakerEmbedding", back_populates="speaker", cascade="all, delete-orphan",
    )

    # Link to User account (for voice authentication)
    user = relationship(
        "User", back_populates="speaker", uselist=False,
        foreign_keys="User.speaker_id",
    )


class SpeakerEmbedding(Base):
    """Voice embedding for a speaker (several per speaker for better recognition)."""
    __tablename__ = "speaker_embeddings"

    id = Column(Integer, primary_key=True, index=True)
    speaker_id = Column(Integer, ForeignKey("speakers.id", ondelete="CASCADE"), nullable=False, index=True)
    embedding = Column(Text, nullable=False)         # Base64-encoded numpy array
    sample_duration = Column(Integer, nullable=True)  # Sample duration in milliseconds
    created_at = Column(DateTime, default=_utcnow)

    # Relationships
    speaker = relationship("Speaker", back_populates="embeddings")


class SpeakerCandidate(Base):
    """Review-bucket candidate: an unmatched (unknown) voice embedding captured
    under controlled recognition (Phase 3) instead of auto-enrolling a polluting
    "Unbekannter Sprecher". The admin reviews these and either promotes them to a
    named enrolled speaker or dismisses them. Migration pc20260707.
    See docs/design/speaker-enrollment-redesign.md."""
    __tablename__ = "speaker_candidates"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    embedding = Column(Text, nullable=False)         # Base64-encoded ONNX embedding
    best_score = Column(Float, nullable=True)        # cosine to the nearest enrolled profile
    best_speaker_id = Column(
        Integer, ForeignKey("speakers.id", ondelete="SET NULL"), nullable=True, index=True,
    )
    audio_duration_s = Column(Float, nullable=True)
    created_at = Column(DateTime, default=_utcnow, index=True)


class SpeakerVocabularyCorpus(Base):
    """Raw confirmed-speaker transcripts mined for per-user STT bias.

    Privacy: `circle_tier` defaults to 0 (self) — these are private speech
    samples and must never cross-bias other users' STT. Only persisted for
    real (non-auto-enrolled) users with confidence above the recognition
    threshold. The batch tokenizer reads from here and writes summaries
    into `SpeakerVocabulary`.
    """
    __tablename__ = "speaker_vocabulary_corpus"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    text = Column(Text, nullable=False)
    language = Column(String(10), nullable=False, default="de")
    circle_tier = Column(SmallInteger, nullable=False, default=0)
    created_at = Column(DateTime, default=_utcnow, nullable=False, index=True)


class SpeakerVocabulary(Base):
    """Per-user term frequencies, periodically rebuilt by the batch tokenizer.

    The Whisper prompt builder's vocab handler queries the top-N terms by
    frequency for the active speaker and folds them into the initial_prompt.
    Cold start (no rows) means the handler returns None → platform default
    fixed-structure prompt is used instead.
    """
    __tablename__ = "speaker_vocabulary"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    term = Column(String(100), nullable=False)
    frequency = Column(Integer, nullable=False, default=0)
    language = Column(String(10), nullable=False, default="de")
    circle_tier = Column(SmallInteger, nullable=False, default=0)
    last_updated = Column(DateTime, default=_utcnow, nullable=False)

    # Composite index used by the prompt-builder's read path (top-N terms by
    # frequency for a given user+language). Declared here so Alembic
    # autogenerate sees it on subsequent revisions and doesn't emit spurious
    # diffs for a "missing" index.
    __table_args__ = (
        UniqueConstraint("user_id", "term", "language", name="uq_speaker_vocab_user_term_lang"),
        Index(
            "ix_speaker_vocab_user_lang_freq",
            "user_id", "language", frequency.desc(),
        ),
    )


# --- Room management, device, and output-device models ---
#
# These moved to ha_glue/models/database.py as part of Phase 1 of the
# Renfield open-source extraction. They are re-exported at the bottom of
# this file for backwards compatibility during the Week 1-4 transition.
# New code should import directly from ha_glue.models.database.


# =============================================================================
# RAG (Retrieval-Augmented Generation) Models
# =============================================================================

class KnowledgeBase(Base):
    """A grouping of documents for RAG"""
    __tablename__ = "knowledge_bases"
    # A name is unique PER OWNER (one ingest inbox per person), and NULLS NOT
    # DISTINCT so two ownerless KBs of one name cannot exist either. Migration
    # pc20261031_kb_name_per_owner replaced the global UNIQUE(name).
    __table_args__ = (
        Index(
            "uq_knowledge_bases_name_owner",
            "name", "owner_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    is_active = Column(Boolean, default=True)

    # Ownership (nullable for legacy KBs)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)

    # Public KBs are visible to all users with at least kb.shared permission
    is_public = Column(Boolean, default=False, nullable=False)

    # Circles v1: default circle tier for new chunks of this KB.
    # Per-chunk circle_tier on document_chunks may override this default.
    # Back-fill from is_public during pc20260420_circles_v1 migration.
    default_circle_tier = Column(Integer, nullable=False, default=0)

    # Timestamps
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    # Relationships
    documents = relationship("Document", back_populates="knowledge_base", cascade="all, delete-orphan")
    owner = relationship("User", back_populates="knowledge_bases", foreign_keys=[owner_id])
    # A KB-level share is a `KBShare` row (pc20261101_kb_shares). It is
    # evaluated at query time, so it covers documents added to the KB later.
    # Per-document AtomExplicitGrant rows written by older share code (and by
    # pc20260420_circles_v1_schema.py from the dropped `kb_permissions`) are
    # kept: they open their documents, but give NO KB level (#1446) — see
    # services/kb_shares_service.py.


class Project(Base):
    """Business-instance project (Phase 1).

    A lightweight container that owns exactly ONE KnowledgeBase (``knowledge_base_id``,
    1:1 — enforced in ``services/project_service.py``), giving a project its own
    tier-scoped document/chat history for RAG. Meetings, timeline, and the
    minutes pipeline are later phases (business-instance plan §7) and are NOT
    modelled here.

    Gated by ``settings.projects_enabled``; the household instance leaves it off.
    """
    __tablename__ = "projects"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)

    # Ownership (nullable for auth-disabled single-user deploys, mirrors KnowledgeBase).
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)

    # The project's dedicated KnowledgeBase (1:1). Nullable so a half-built row is
    # never a hard failure; the service always links a fresh KB on create.
    knowledge_base_id = Column(Integer, ForeignKey("knowledge_bases.id", ondelete="SET NULL"), nullable=True, index=True)

    # Circles v1 tier for team/project access. Default 2 = household/team.
    circle_tier = Column(Integer, nullable=False, default=2)

    status = Column(String(50), nullable=False, default="active")

    created_at = Column(DateTime, default=_utcnow)

    knowledge_base = relationship("KnowledgeBase", foreign_keys=[knowledge_base_id])


class Meeting(Base):
    """Multi-speaker meeting recording → speaker-attributed transcript (§2).

    Lean §2 schema (docs/design/meeting-transcription.md): an uploaded recording
    becomes a ``pending`` row, a dedicated Redis-Streams worker runs
    diarization + ASR on the voice-server, and the rendered transcript is
    ingested into the target KB as ``transcript_document_id``. Gated by
    ``settings.meeting_transcription_enabled``; both instances leave it off.

    ``consent_confirmed`` is REQUIRED at upload from day one (DE workplace
    recording — designed in, not bolted on).
    """
    __tablename__ = "meetings"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)

    # Ownership (nullable for auth-disabled single-user deploys, mirrors Project).
    owner_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)

    # Optional business-instance Project scope (Phase 4A). SET NULL so deleting a
    # project de-scopes the meeting. Surfaces the meeting on /projects/{id} timeline.
    project_id = Column(
        Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True
    )

    # Circles v1 tier. Default 2 = household/team — a meeting is a shared artifact.
    # The tier said "shared" from the start while the read paths filtered on
    # owner EQUALITY; the atom below is what lets `circle_sql` make the declared
    # tier true. Nullable for the same reason as on Conversation: a meeting
    # without an owner has no atom to hang a grant on.
    circle_tier = Column(Integer, nullable=False, default=2)
    atom_id = Column(
        String(36), ForeignKey("atoms.atom_id", ondelete="CASCADE"),
        nullable=True, index=True,
    )

    title = Column(String(255), nullable=True)
    date = Column(Date, nullable=True)  # meeting date (distinct from created_at)

    # Spoken language for ASR. NULL = the voice-server default (backward-compat);
    # "auto" = whisper auto-detect; an ISO code ("en"/"de") forces it. The meeting
    # ASR path used to hardcode German, so English meetings came back as German —
    # this lets the mixed EN/DE customer base pick per meeting.
    language = Column(String(8), nullable=True)

    # Pipeline state machine: pending -> processing -> completed | failed.
    status = Column(String(50), nullable=False, default="pending", index=True)
    error = Column(Text, nullable=True)

    # Row-level in-flight guard (design D13): the worker refreshes this while a
    # (up to meeting_max_duration_h) job runs, so a redelivery can tell a
    # genuinely-running job (fresh heartbeat -> wait) from a dead one (retry).
    heartbeat_at = Column(DateTime, nullable=True)

    # Diarized + attributed transcript turns (list of {speaker, start_s, end_s,
    # text, ...}). Null until the worker completes. cross-dialect JSONB.
    segments = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)

    # The ingested transcript Document (1:1). Stays STABLE across re-attribution
    # (re-render overwrites the file + reindexes, never a new ingest_document).
    transcript_document_id = Column(Integer, ForeignKey("documents.id", ondelete="SET NULL"), nullable=True, index=True)

    # Consent is mandatory at upload (route rejects false with 422); the column
    # default is false so a row can never exist claiming consent it never got.
    consent_confirmed = Column(Boolean, nullable=False, default=False, server_default="false")
    consent_note = Column(Text, nullable=True)

    # Retention mechanism (not a status): a daily job deletes meetings past this.
    retention_until = Column(DateTime, nullable=True)

    # === Phase 3: minutes (summary / decisions / action-items), additive ===
    # Draft or confirmed minutes as {summary, decisions[], action_items[]} — one
    # JSONB blob (v1; promote to a child table only if per-item state is needed).
    # minutes_status gates the UI + ingest: none -> draft (LLM produced, awaiting
    # human confirm) -> confirmed (rendered into the transcript document).
    minutes = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    minutes_status = Column(String(20), nullable=False, default="none", server_default="none")
    minutes_generated_at = Column(DateTime, nullable=True)
    minutes_confirmed_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=_utcnow)


class MeetingSpeakerFingerprint(Base):
    """Cross-meeting speaker identity (§2 redesign Track A, Phase 1).

    A stable ANONYMOUS fingerprint — an owner-scoped ECAPA centroid that lets a
    diarized speaker cluster in one meeting be recognised as the same person in
    another WITHOUT knowing who they are ("Speaker A1B2"). Optionally bound to a
    real :class:`Speaker` once a human labels it (merge-on-enroll). This is the
    "hard half" of Track A — a new table, not wiring — and stays gated behind the
    calibration-spike go/no-go (docs/design/meeting-kg-and-speaker-identity.md).

    The centroid is stored twice: ``centroid_b64`` (base64 float32[192], the
    dialect-agnostic source of truth that also works on the sqlite test harness,
    mirroring :class:`SpeakerEmbedding`) and ``centroid`` (a pgvector column,
    Postgres-only, backing the HNSW nearest-neighbour search across fingerprints,
    mirroring the ``document_chunks`` halfvec-cast index). The matching MATH is
    reused from the live speaker resolver's cosine/margin, but behind a
    meeting-specific gate that NEVER auto-enrolls into the live speaker pool.
    """
    __tablename__ = "meeting_speaker_fingerprints"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)

    # Owner-scoped (nullable for auth-off single-user; SET NULL mirrors Meeting/
    # Project/Note — a deleted owner de-scopes rather than drops the identity).
    owner_user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )

    # Stable anonymous label shown until a human enrolls it ("Speaker A1B2").
    # Unique per owner — enforced by a Postgres unique index (migration) +
    # service get-or-create (the NULL-owner auth-off case is service-guarded,
    # since Postgres treats each NULL owner as distinct — the notes-title pattern).
    label = Column(String(64), nullable=False)

    # ECAPA-TDNN 192-dim centroid (mean of contributing clusters' unit-normed
    # embeddings). ``centroid_b64`` is the source of truth; ``centroid`` is the
    # Postgres-only HNSW search copy (Text on sqlite — no pgvector).
    centroid_b64 = Column(Text, nullable=False)
    centroid = Column(
        Vector(192) if PGVECTOR_AVAILABLE else Text, nullable=True
    )

    # Bound to a real enrolled Speaker once a human labels the fingerprint
    # (merge-on-enroll). SET NULL so deleting the Speaker keeps the cross-meeting
    # fingerprint (identity survives, just un-named again).
    speaker_id = Column(
        Integer, ForeignKey("speakers.id", ondelete="SET NULL"), nullable=True, index=True
    )

    # How many diarized clusters have been folded into the running-mean centroid.
    sample_count = Column(Integer, nullable=False, default=1, server_default="1")

    # Human-confirmed real name once someone relabels this fingerprint in ANY
    # meeting (merge-on-enroll). OWNER-SCOPED here (not the global Speaker pool)
    # so two owners' same-named people stay distinct on the business instance;
    # `speaker_id` above stays for a future deliberate voice-profile binding.
    person_name = Column(String(100), nullable=True)

    # Circles v1 tier — inherits the meeting's tier (default 2 = household/team,
    # mirrors Meeting.circle_tier). Owner-scoped + tiered.
    circle_tier = Column(Integer, nullable=False, default=2, server_default="2")

    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    speaker = relationship("Speaker")


# Document Chunk Embedding Dimension (configurable, default: nomic-embed-text = 768).
# Defined here — BEFORE Document — because Document.content_embedding references it
# in its class body (every other model that uses it is defined further below).
EMBEDDING_DIMENSION = settings.embedding_dimension


class Document(Base):
    """Uploaded documents (metadata)"""
    __tablename__ = "documents"

    # Unique on (file_hash, knowledge_base_id) closes the concurrent-upload
    # race: two requests that both pass the SELECT-based duplicate check
    # can race to INSERT — this constraint converts the loser into an
    # IntegrityError which the route maps to 409. Migration c3d4e5f6g7h8
    # uses NULLS NOT DISTINCT on Postgres so the global-RAG case
    # (knowledge_base_id IS NULL) is also covered.
    __table_args__ = (
        UniqueConstraint(
            "file_hash", "knowledge_base_id",
            name="uq_documents_file_hash_kb",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    knowledge_base_id = Column(Integer, ForeignKey("knowledge_bases.id"), nullable=True, index=True)

    # File Info
    filename = Column(String(255), nullable=False)
    file_path = Column(String(512), nullable=False)
    file_type = Column(String(50))  # pdf, docx, txt, etc.
    file_size = Column(Integer)     # in bytes
    file_hash = Column(String(64), nullable=True, index=True)  # SHA256 hash for duplicate detection

    # Processing Status
    status = Column(String(50), default="pending", index=True)  # pending, processing, completed, failed
    error_message = Column(Text, nullable=True)

    # Metadata (extracted from the document)
    title = Column(String(512), nullable=True)
    # Human-meaningful title synthesized from Schicht A facts (issuer + type +
    # date), generated by the LLM at extraction time. Used as the display name in
    # the UI when present; falls back to title → filename. See
    # services/schicht_a_extractor.generate_document_title.
    generated_title = Column(String(512), nullable=True)
    author = Column(String(255), nullable=True)
    page_count = Column(Integer, nullable=True)
    chunk_count = Column(Integer, default=0)

    # Ingest provenance (§2 D14): NULL for legacy/normal-upload docs;
    # "meeting_transcript" marks a §2 transcript so the Schicht-A extraction
    # hook SKIPS it — no phantom obligations/calendar events mined from meeting
    # small talk (purpose-built action-item extraction comes with the minutes
    # phase). Additive; migration pc20260714b_document_source.
    source = Column(String(30), nullable=True)

    # Folder-ingest Paperless leg (D2/D10). Tracks whether this document has
    # been filed into Paperless by the folder-ingest bridge, so a re-pushed
    # already-completed document runs ONLY the still-missing Paperless step
    # instead of re-ingesting. NULL = never attempted (normal uploads, and
    # existing rows pre-migration); see PAPERLESS_STATE_* constants below.
    # "done" (filed / duplicate-marker terminal / skipped) is the only value
    # that counts as paperless-done for the dedup matrix.
    paperless_state = Column(String(20), nullable=True)
    # The resulting Paperless document id once filed (from await_consume_result).
    # NULL = never filed, or filed before pc20260613 (recoverable via the
    # filename+date match in bin/backfill_paperless_metadata.py).
    paperless_document_id = Column(Integer, nullable=True)
    # The last submitted Paperless consume task_id (from upload_document). Persisted
    # BEFORE the consume await so a retry re-POLLS the same task (await_consume_result)
    # instead of re-uploading — the fix for the folder-ingest re-ingest loop that
    # created thousands of duplicate copies of one file (2026-08). Cleared when the
    # doc settles (done/failed) or is reset for a fresh attempt. Migration
    # pc20260825_paperless_task_id. NULL = no outstanding upload.
    paperless_task_id = Column(String(255), nullable=True)

    # Operator flag (set from the Paperless Audit page's "low-quality OCR" tab):
    # when True, this document is deliberately ignored by the low-quality-chunk
    # cleanup (bin/purge_low_quality_chunks.py) and can be filtered out of the
    # audit UI. Additive; migration pc20260618_doc_quality_ignored.
    quality_ignored = Column(
        Boolean, nullable=False, server_default=sa_text("false"), default=False
    )

    # PDF-split lineage: set on a child document produced by splitting a
    # multi-document PDF; points at the archived combined original (which ends
    # in status='split_archived' with no chunks). SET NULL so deleting the
    # archived parent never cascades into the ingested children.
    split_from_document_id = Column(
        Integer,
        ForeignKey("documents.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Row-level in-flight claim while status='split_pending' (slow split lane).
    # Mirrors Meeting.heartbeat_at: split jobs are unbounded-duration (per-page
    # VLM on arbitrarily large scans), so reclaim keys on heartbeat staleness,
    # never on an estimated duration.
    split_heartbeat_at = Column(DateTime, nullable=True)

    # KB near-duplicate resolution (#1170): set on the LOSER when the owner
    # resolves a document_duplicate_proposals pair with resolution='supersede'.
    # Points at the surviving document. A superseded document is excluded from
    # retrieval/search/listing (WHERE superseded_by_document_id IS NULL) — a
    # recoverable alternative to hard-delete (nulling it un-supersedes). SET NULL
    # so deleting the survivor never cascades into the superseded loser.
    superseded_by_document_id = Column(
        Integer,
        ForeignKey("documents.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Timestamps
    created_at = Column(DateTime, default=_utcnow)
    processed_at = Column(DateTime, nullable=True)
    # When the post-ingest chain (KG, Schicht A facts/title/date, Paperless
    # filing) last FINISHED for the current processing run (#1827). Reset to
    # NULL whenever the document reaches 'completed'; the chain sets it at its
    # end. A completed document with NULL here lost its chain (rollout, crash)
    # and is picked up by the document worker's catch-up sweep. Migration
    # pc20261220_post_ingest_marker (backfilled for documents processed before).
    post_ingest_completed_at = Column(DateTime, nullable=True)
    # Runs of the chain in a row that could not build all facts or graph parts
    # (model server down, ...). NULL = the last run was complete, or predates this.
    post_ingest_failures = Column(Integer, nullable=True)
    # The owner the addressee rule last gave this document (#1850,
    # services/document_addressee.py). NULL = the rule never ran. When the
    # effective owner later differs from this value, somebody moved the document
    # by hand and a re-run of the rule leaves the ownership alone. SET NULL: pure
    # provenance must never block deleting a user. Migration pc20261220b.
    addressee_owner_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # Why the addressee rule HOLDS the document where it is although it names
    # somebody else (#1850): ``'target_duplicate'`` -- the addressee already has
    # this file in her inbox, so the move would break the (file_hash, kb)
    # uniqueness. The addressee gets an explicit grant instead and a re-run does
    # not retry the move. NULL = nothing held. Migration pc20261220b.
    addressee_hold = Column(String(32), nullable=True)
    # Who DELIVERED the document (#1850): the provisional owner an auto-ingest
    # bridge filed it under (an explicit credential/mailbox owner, or the admin
    # account for an ownerless one); a PDF-split child inherits its parent's.
    # The addressee rule's fallback when no addressee matches. Written only while
    # the rule is on; NULL = delivered before (the rule then reads the holder).
    # SET NULL: provenance never blocks deleting a user. Migration pc20261220b.
    ingest_owner_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # The document's OWN date (invoice/letter date), derived at Schicht-A
    # extraction by services/document_date.derive_document_date (explicit
    # document-date fact → event/period fact → the generated title's date; never an
    # obligation/deadline; the latter two only up to created_at + a small
    # tolerance) — distinct from created_at (the import timestamp). NULL when no
    # date is derivable. Lets /wissen/dokumente sort by document date. Migration
    # pc20260831; backfilled by bin/backfill_document_dates.py.
    document_date = Column(Date, nullable=True, index=True)

    # Circles v2 (atoms-per-document): the access-control unit moved from
    # per-chunk to per-document (see docs/design/atoms-granularity.md). The
    # atoms row carries atom_type='kb_document' and owner/policy; chunks no
    # longer carry atom_id themselves but keep a denormalized circle_tier
    # mirrored from this column for fast SQL retrieval filters.
    atom_id = Column(String(36), ForeignKey("atoms.atom_id", ondelete="CASCADE"), nullable=True, index=True)
    circle_tier = Column(Integer, nullable=False, default=0)

    # Multilingual FTS over generated_title + title + filename — a Postgres
    # GENERATED STORED column (migration pc20260829_documents_fts). FetchedValue()
    # keeps it out of ORM INSERTs (writing a GENERATED column raises); on sqlite
    # it is a plain nullable TSVECTOR (document_search has an ILIKE fallback).
    search_vector = Column(TSVECTOR, FetchedValue(), nullable=True)

    # Document-level content embedding = mean of the doc's chunk embeddings,
    # populated best-effort at ingest (np.mean). Backs the KB near-duplicate
    # text-similarity signal (#1170 P3) — a halfvec cosine self-join. NULL until
    # embedded / backfilled (bin/backfill_document_content_embeddings.py).
    # Migration pc20260901; HNSW index on the ::halfvec cast.
    content_embedding = Column(
        Vector(EMBEDDING_DIMENSION) if PGVECTOR_AVAILABLE else Text,
        nullable=True,
    )

    # Relationships
    knowledge_base = relationship("KnowledgeBase", back_populates="documents")
    chunks = relationship("DocumentChunk", back_populates="document", cascade="all, delete-orphan")


class DocumentChunk(Base):
    """
    Text chunks with an embedding vector, for RAG

    Every document is split into smaller chunks, each indexed individually in
    the vector database.
    """
    __tablename__ = "document_chunks"

    id = Column(Integer, primary_key=True, index=True)
    document_id = Column(Integer, ForeignKey("documents.id"), nullable=False, index=True)

    # Content
    content = Column(Text, nullable=False)

    # Embedding Vector (768 dimensions for nomic-embed-text)
    # Uses pgvector extension for vector similarity search
    embedding = Column(
        Vector(EMBEDDING_DIMENSION) if PGVECTOR_AVAILABLE else Text,
        nullable=True
    )

    # Parent-Child Chunking (parent_chunk_id references larger parent chunk).
    # ON DELETE CASCADE added in pc20260530_dph: defends raw-SQL deletes on
    # parent chunks. ORM-mediated deletes already cascade Python-side via
    # the `chunks` cascade='all,delete-orphan' on Document.
    parent_chunk_id = Column(
        Integer,
        ForeignKey("document_chunks.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    # Chunk Metadata
    chunk_index = Column(Integer)           # Position in the document (0-based)
    page_number = Column(Integer, nullable=True)
    section_title = Column(String(512), nullable=True)
    chunk_type = Column(String(50), default="paragraph")  # paragraph, table, code, formula, parent

    # Full-text search vector. Post-pc20260529 this is a Postgres GENERATED
    # STORED column that unions to_tsvector across all FTS_LANGUAGES
    # (DE/EN/FR/IT/ES/NL). READ-ONLY from the app: Postgres rejects any
    # INSERT/UPDATE that supplies a value with `cannot insert a non-DEFAULT
    # value into column "search_vector"`. The `FetchedValue()` marker
    # tells SQLAlchemy to leave the column out of INSERTs/UPDATEs entirely
    # so ORM-level row creation works against the GENERATED schema.
    # Sqlite-shimmed test runs ignore the marker (it's a Postgres-only
    # semantic). The DDL itself lives in the alembic migration; this
    # declaration only governs ORM behavior.
    search_vector = Column(TSVECTOR, FetchedValue(), nullable=True)

    # Additional metadata (JSON, for flexibility)
    chunk_metadata = Column(JSON, nullable=True)  # Renamed from 'metadata' (reserved by SQLAlchemy)

    # Circles v2 (atoms-per-document): chunks no longer carry atom_id. The
    # access-control unit is the parent Document — retrieval joins chunks →
    # documents and filters on documents.atom_id / documents.circle_tier.
    # circle_tier is kept here as a denormalized mirror of
    # Document.circle_tier so existing pgvector queries that filter on the
    # chunk-level tier continue to work without the JOIN for hot paths.
    # AtomService.update_tier on a kb_document atom cascades into this
    # column via UPDATE document_chunks SET circle_tier=? WHERE document_id=?.
    # (Dropped in pc20260423_atoms_per_document migration.)
    circle_tier = Column(Integer, nullable=False, default=0)

    # Timestamps
    created_at = Column(DateTime, default=_utcnow)

    # Relationships
    document = relationship("Document", back_populates="chunks")
    parent_chunk = relationship("DocumentChunk", remote_side=[id], foreign_keys=[parent_chunk_id])

    # Vector-search index is created at migration time, NOT by SQLAlchemy
    # `create_all`. Currently HNSW with halfvec cast (production runs
    # 2560-dim embeddings via qwen3-embedding:4b — pgvector 0.8.1 limits
    # regular `vector` to 2000-dim, so the index uses
    # `embedding::halfvec(<dim>)` where <dim> matches the active
    # embedding_dimension at the time of the latest resize migration —
    # 2560 in production today):
    #
    #   CREATE INDEX idx_document_chunks_embedding_hnsw
    #   ON document_chunks
    #   USING hnsw ((embedding::halfvec(2560)) halfvec_cosine_ops)
    #   WITH (m = 16, ef_construction = 64);
    #
    # Originally created as IVFFlat by b2c3d4e5f6g7_add_rag_tables.py and
    # converted by j0k1l2m3n4o5_add_fk_indexes_and_hnsw.py. Index gets
    # auto-dropped + recreated whenever the column type changes (see
    # cce1984705df_resize_embedding_vectors_768_to_2560.py).


# =============================================================================
# Chat Upload Model
# =============================================================================

# Upload Status Constants
UPLOAD_STATUS_PROCESSING = "processing"
UPLOAD_STATUS_COMPLETED = "completed"
UPLOAD_STATUS_FAILED = "failed"

UPLOAD_STATUSES = [UPLOAD_STATUS_PROCESSING, UPLOAD_STATUS_COMPLETED, UPLOAD_STATUS_FAILED]


class ChatUpload(Base):
    """A document uploaded directly in the chat (no RAG indexing)"""
    __tablename__ = "chat_uploads"

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(String(128), nullable=False, index=True)
    document_id = Column(Integer, ForeignKey("documents.id"), nullable=True)
    filename = Column(String(255), nullable=False)
    file_type = Column(String(50))
    file_size = Column(Integer)
    file_hash = Column(String(64), nullable=True, index=True)
    extracted_text = Column(Text, nullable=True)
    status = Column(String(50), default=UPLOAD_STATUS_PROCESSING, index=True)
    error_message = Column(Text, nullable=True)
    knowledge_base_id = Column(Integer, ForeignKey("knowledge_bases.id"), nullable=True)
    file_path = Column(String(512), nullable=True)
    # Who attached the file (#1459): set server-side from the authenticated
    # caller, never from a request field. NULL on rows from before the column
    # existed and under auth off without a user — those keep the owner-only
    # rule for filing (/index, /email).
    uploaded_by_user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True,
    )
    # A requested Paperless filing that the split-aware route hands to the
    # decoupled filing leg (services/chat_paperless_split.py): "requested" until
    # it reached the KB document, then "settled". NULL = never requested there.
    paperless_intent = Column(String(16), nullable=True)
    created_at = Column(DateTime, default=_utcnow)


CHAT_PAPERLESS_INTENT_REQUESTED = "requested"
CHAT_PAPERLESS_INTENT_SETTLED = "settled"


class PaperlessPendingConfirm(Base):
    """Transient state between paperless-confirm tool turns.

    ``forward_attachment_to_paperless`` writes one of these rows during
    the cold-start window (first N uploads per user) when it needs the
    user's approval before firing the final Paperless upload.
    ``paperless_commit_upload`` reads the row, fires the upload on
    "ja" / deletes it on "nein", and cleans up.

    Abandoned rows (user walks away, never answers) get swept after
    24 h by the PR 4 cleanup job. See
    ``docs/design/paperless-llm-metadata.md`` § Confirm flow state machine.
    """
    __tablename__ = "paperless_pending_confirms"

    confirm_token = Column(String(36), primary_key=True)  # uuid4
    attachment_id = Column(
        Integer,
        ForeignKey("chat_uploads.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Width matches ChatUpload.session_id — smaller truncates/fails on
    # real Postgres when session ids exceed 64 chars.
    session_id = Column(String(128), nullable=False, index=True)
    # Nullable so AUTH_ENABLED=false (single-user dev) works: the tool
    # gets user_id=None from the executor and stores NULL here rather
    # than crashing on the FK constraint. Cold-start counter
    # increments skip for NULL users.
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
    )
    # Raw LLM response (pre-fuzzy, pre-validation). Needed for diff
    # computation when the user approves and the post-fuzzy differs.
    llm_output = Column(JSON, nullable=False)
    # Post-fuzzy, post-validation. This is what the user sees and
    # approves in the confirm preview.
    post_fuzzy_output = Column(JSON, nullable=False)
    # FieldResolution[] (column name kept for legacy reasons) — one per
    # extracted field that did NOT resolve to an exact taxonomy hit.
    # Carries extracted_value + near-match candidates the user picks
    # from in the confirm preview. The commit tool reads this back to
    # turn the user's response into final field values + create_*
    # calls.
    proposals = Column(JSON, nullable=False, default=list, server_default="[]")
    # Caps the ambiguous-response loop so a user who keeps typing
    # "hmmm" can't pin the row indefinitely.
    edit_rounds = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, default=_utcnow)


class PaperlessExtractionExample(Base):
    """Correction-feedback source. Primary fill: confirm-time diffs
    written by ``paperless_commit_upload`` when the user approves an
    extraction with non-trivial new-entry proposals. Secondary fill:
    the PR 4 sweeper reading Paperless-UI edits within 1 h of upload.

    PR 3 reads the table to augment future extraction prompts with
    the N most relevant past corrections (embedding similarity over
    ``doc_text``). See
    ``docs/design/paperless-llm-metadata.md`` § Correction feedback loop.
    """
    __tablename__ = "paperless_extraction_examples"

    id = Column(Integer, primary_key=True)
    doc_text = Column(Text, nullable=False)
    llm_output = Column(JSON, nullable=False)
    user_approved = Column(JSON, nullable=False)
    # 'confirm_diff' (primary), 'paperless_ui_sweep' (secondary, PR 4),
    # or 'seed' for any manually-seeded starter examples.
    source = Column(String(32), nullable=False, index=True)
    # Set by PR 4's no-re-edit filter when a ui_sweep correction turns
    # out to be taxonomy drift rather than an extraction error. The
    # prompt-augmentation reader ignores superseded rows.
    superseded = Column(Boolean, nullable=False, default=False, server_default="false")
    # PR 3: doc_text embedding for similarity retrieval. Nullable so
    # rows persisted before the embedding step succeeds (or pre-PR 3
    # rows) are still kept for the raw diff signal — they just won't
    # surface via the retriever.
    doc_text_embedding = Column(
        Vector(EMBEDDING_DIMENSION) if PGVECTOR_AVAILABLE else Text,
        nullable=True,
    )
    # PR 3: owner-only scoping. Nullable to support AUTH_ENABLED=false
    # dev setups where the agent has no user_id. Retrieval filters on
    # this column so user A's corrections never surface in user B's
    # extraction prompt.
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    created_at = Column(DateTime, default=_utcnow)


class PaperlessUploadTracking(Base):
    """Records every successful Paperless upload so the PR 4 UI-edit
    sweeper can detect when the user later edits the metadata in the
    Paperless UI.

    Row is inserted after ``mcp.paperless.upload_document`` returns
    a document_id (both the confirm-flow path in ``paperless_commit_tool``
    and the silent-past-cap path in ``chat_upload_tool``). Once the
    sweeper has compared the stored ``original_metadata`` against the
    live Paperless state, ``swept_at`` is set and the row becomes
    inert.
    """
    __tablename__ = "paperless_upload_tracking"
    # One ChatUpload maps to exactly one Paperless document, so exactly one
    # tracking row. The UNIQUE constraint is the concurrency backstop for the
    # #658 finalize idempotency: a live task and a reconciler pass that race
    # past the read-check can't both insert (the loser gets an IntegrityError,
    # handled in paperless_commit_tool._finalize_paperless_commit).
    __table_args__ = (
        UniqueConstraint(
            "chat_upload_id", name="uq_paperless_upload_tracking_chat_upload_id"
        ),
    )

    id = Column(Integer, primary_key=True)
    chat_upload_id = Column(
        Integer,
        ForeignKey("chat_uploads.id", ondelete="CASCADE"),
        nullable=False,
    )
    paperless_document_id = Column(Integer, nullable=False)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    uploaded_at = Column(DateTime, nullable=False, default=_utcnow)
    # Exactly what we sent to Paperless — the diff baseline.
    original_metadata = Column(JSON, nullable=False)
    # OCR extract the extractor saw. Persisted so a later ui_sweep row
    # carries the same doc_text shape as a confirm_diff row would.
    doc_text = Column(Text, nullable=True)
    # NULL until the sweeper processes this row.
    swept_at = Column(DateTime, nullable=True, index=True)


class PaperlessPendingFinalize(Base):
    """Durable intent for the async Paperless commit's background finalize (#658).

    ``paperless_commit_tool._finalize_paperless_commit`` runs fire-and-forget: it
    polls the Paperless consume task (<=300s), applies the deferred metadata PATCH
    (created_date/storage_path/custom_fields), and writes the
    PaperlessUploadTracking row. If the consume exceeds the poll window OR the pod
    restarts mid-poll, that in-memory task is lost — the PATCH never lands and no
    tracking row is written, silently.

    This row persists the finalize intent BEFORE the background task spawns, so
    ``paperless_finalize_reconciler`` can re-run a lost finalize (poll the same
    task_id → PATCH → tracking). ``finalized_at`` is stamped once the finalize
    completes; the reconciler only picks up still-NULL rows past a grace window.
    """
    __tablename__ = "paperless_pending_finalize"

    id = Column(Integer, primary_key=True)
    # Paperless consume task id to poll for the resulting document id.
    task_id = Column(String(255), nullable=False)
    chat_upload_id = Column(
        Integer,
        ForeignKey("chat_uploads.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    session_id = Column(String(255), nullable=True)
    filename = Column(String(1024), nullable=False)
    # Deferred PATCH (storage_path/created_date/custom_fields) to reapply once the
    # document id exists — the metadata Paperless drops on the initial upload.
    deferred_patch = Column(JSON, nullable=False, default=dict)
    # The approved field set → PaperlessUploadTracking.original_metadata baseline.
    original_metadata = Column(JSON, nullable=False, default=dict)
    created_note = Column(Text, nullable=True)
    doc_text = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    # NULL until the finalize completes; the reconciler only re-runs NULL rows.
    finalized_at = Column(DateTime, nullable=True)
    attempts = Column(Integer, nullable=False, default=0)


class EmailIngestLog(Base):
    """Per-attachment provenance + idempotency ledger for email auto-ingest.

    The renfield-mcp-email-ingest watcher pushes each allowlisted attachment to
    POST /api/email-ingest/document; the bridge records one row per
    (mailbox_id, message_id, attachment_sha256) here. Two jobs:

    - **Provenance/audit:** which email (mailbox + Message-ID + sender/subject)
      a given Document came from — not stored on Document itself.
    - **Idempotency:** the UNIQUE (mailbox_id, message_id, attachment_sha256)
      lets a re-pushed email short-circuit to `duplicate` even before the
      content-hash dedup (and keyed by mailbox so two spheres never collide).

    ``document_id`` is the resulting Document (NULL when the push was rejected
    before a row was created, e.g. failed/oversize); ``status`` mirrors the
    4-state IngestStatus the bridge returned.
    """
    __tablename__ = "email_ingest_log"
    __table_args__ = (
        UniqueConstraint(
            "mailbox_id", "message_id", "attachment_sha256",
            name="uq_email_ingest_mailbox_msg_attachment",
        ),
    )

    id = Column(Integer, primary_key=True)
    mailbox_id = Column(String(120), nullable=False, index=True)
    message_id = Column(String(998), nullable=False)  # RFC 5322 line-length cap
    attachment_sha256 = Column(String(64), nullable=False)
    document_id = Column(
        Integer, ForeignKey("documents.id", ondelete="SET NULL"), nullable=True, index=True
    )
    sender = Column(String(320), nullable=True)  # RFC 5321 max addr length
    subject = Column(Text, nullable=True)
    status = Column(String(20), nullable=True)  # IngestStatus value at record time
    created_at = Column(DateTime, default=_utcnow)


EMAIL_TRIAGE_TRIAL = "trial"  # judged only, the mailbox imports nothing yet
EMAIL_TRIAGE_SKIPPED = "skipped"  # not an invoice; the row names nothing
EMAIL_TRIAGE_PENDING = "pending"  # held for the owner
EMAIL_TRIAGE_IMPORTING = "importing"
EMAIL_TRIAGE_IMPORTED = "imported"
EMAIL_TRIAGE_REJECTED = "rejected"
EMAIL_TRIAGE_FAILED = "failed"
EMAIL_TRIAGE_MOVING = "moving"  # on its way to a paired instance
EMAIL_TRIAGE_MOVED = "moved"  # there; the row names nothing


class EmailTriageItem(Base):
    """One judged attachment of a triaged mailbox (services/email_triage.py).

    A row judged ``other`` (and a rejected one) keeps hashes only: message_id,
    sender, subject and filename stay NULL.
    """
    __tablename__ = "email_triage_items"
    __table_args__ = (
        UniqueConstraint(
            "mailbox_id", "message_key", "attachment_sha256",
            name="uq_email_triage_mailbox_msg_attachment",
        ),
    )

    id = Column(Integer, primary_key=True)
    mailbox_id = Column(String(120), nullable=False)
    message_key = Column(String(64), nullable=False)  # sha256 of the Message-ID
    attachment_sha256 = Column(String(64), nullable=False, index=True)
    owner_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    verdict = Column(String(16), nullable=False)
    status = Column(String(16), nullable=False, index=True)
    message_id = Column(String(998), nullable=True)
    sender = Column(String(500), nullable=True)
    subject = Column(String(998), nullable=True)
    filename = Column(String, nullable=True)
    document_id = Column(Integer, ForeignKey("documents.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, default=_utcnow)
    resolved_at = Column(DateTime, nullable=True)
    resolved_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


TRANSFER_QUEUED = "queued"
TRANSFER_SENT = "sent"  # the peer has the file and is building its knowledge
TRANSFER_DONE = "done"  # the peer signed that it is finished; erased here
TRANSFER_FAILED = "failed"  # nothing erased here
TRANSFER_RECEIVED = "received"  # the other side of it: a peer delivered this here


class DocumentTransfer(Base):
    """A document moving to a paired instance (services/document_transfer.py).

    Names nothing of the document: the row outlives it as the record of the move."""
    __tablename__ = "document_transfers"

    id = Column(Integer, primary_key=True)
    document_id = Column(Integer, ForeignKey("documents.id", ondelete="SET NULL"), nullable=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    #: Whose inbox it had come in through, if the addressee rule gave it to user_id.
    ingest_owner_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    #: Instead of a document: an attachment held by the mail triage, never filed here.
    triage_item_id = Column(Integer, ForeignKey("email_triage_items.id", ondelete="SET NULL"), nullable=True)
    peer_user_id = Column(Integer, ForeignKey("peer_users.id", ondelete="SET NULL"), nullable=True)
    sha256 = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False, index=True)
    error = Column(String(80), nullable=True)  # a reason code
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow)


# Document Processing Status Constants
DOC_STATUS_PENDING = "pending"
DOC_STATUS_PROCESSING = "processing"
DOC_STATUS_COMPLETED = "completed"
DOC_STATUS_FAILED = "failed"

# §2 D14: the Document.source value for an ingested meeting transcript. Defined
# here (low-level, no service imports) so both the pipeline that SETS it and the
# Schicht-A hook that GATES on it share one constant — a rename can't silently
# re-open fact-mining on meeting small talk.
MEETING_TRANSCRIPT_SOURCE = "meeting_transcript"
#: Moved here from a paired instance (services/document_transfer.py).
PEER_TRANSFER_SOURCE = "peer_transfer"

DOC_STATUSES = [
    DOC_STATUS_PENDING,
    DOC_STATUS_PROCESSING,
    DOC_STATUS_COMPLETED,
    DOC_STATUS_FAILED,
    # PDF-split lifecycle (defined below) — part of the status contract so
    # consumers enumerating "all known statuses" include split-parked rows.
    "split_pending",
    "split_review",
    "split_archived",
]

# PDF-split lifecycle states (Document.status is a plain String(50) — additive,
# no DB enum). A multi-document PDF detected at ingest moves through:
#   split_pending   handed to the slow split lane (VLM / multi-window), row
#                   claimed via Document.split_heartbeat_at
#   split_review    a boundary proposal awaits owner review (pdf_split_proposals)
#   split_archived  split executed; the combined original is ARCHIVED — bytes
#                   stay on the uploads PVC, row visible with its children via
#                   split_from_document_id, but it has NO chunks (never entered
#                   Docling) and is excluded from retrieval + Paperless.
# classify_existing() treats split_archived as DUPLICATE (a re-pushed combined
# file is already handled) and the two in-flight states as RETRY.
DOC_STATUS_SPLIT_PENDING = "split_pending"
DOC_STATUS_SPLIT_REVIEW = "split_review"
DOC_STATUS_SPLIT_ARCHIVED = "split_archived"

# Statuses meaning "the split lifecycle owns this document": a worker entry for
# such a doc must be acked without normal processing REGARDLESS of the feature
# flag (a flag-off rollback must not resurrect an archived parent), and a
# user_reindex must refuse it. Lives here (import-light) so the worker can
# guard without pulling the splitter's LLM import graph.
DOC_SPLIT_OWNED_STATUSES = (
    DOC_STATUS_SPLIT_PENDING,
    DOC_STATUS_SPLIT_REVIEW,
    DOC_STATUS_SPLIT_ARCHIVED,
)

# Document.source value for a child produced by the PDF splitter (only when the
# parent has no source of its own to inherit).
PDF_SPLIT_CHILD_SOURCE = "pdf_split"

# Document.source value for a file ingested from a watch-folder (SMB/NFS share).
# Used as the provenance gate for the xidra folder-ingest → Simba review flow.
FOLDER_INGEST_SOURCE = "folder_ingest"

# Document.source value for a document CREATED by an email-ingest push (#1850):
# marks it as auto-ingested from the moment the row exists, independent of when
# the email_ingest_log ledger row is written (after the enqueue). Older mailed
# documents carry no source; AUTO_INGEST_SQL still finds them by the ledger.
EMAIL_INGEST_SOURCE = "email_ingest"

# simba_ingest_proposals.status values.
SIMBA_PROPOSAL_PENDING = "pending"
# Intermediate in-flight claim: a confirm() has claimed this row and is mid-upload
# to the tax portal. Prevents a concurrent confirm from re-uploading the same
# (irreversible) document. Reverts to pending when the portal refused it; advances
# to uploaded on a landed upload. A row left here (timeout, process died mid-upload)
# has an unknown outcome: services/simba_upload_outcome.py asks the portal.
SIMBA_PROPOSAL_UPLOADING = "uploading"
SIMBA_PROPOSAL_UPLOADED = "uploaded"
SIMBA_PROPOSAL_REJECTED = "rejected"

# pdf_split_proposals.status values.
PDF_SPLIT_PROPOSAL_PENDING = "pending"
PDF_SPLIT_PROPOSAL_APPROVED = "approved"
PDF_SPLIT_PROPOSAL_REJECTED = "rejected"

# Folder-ingest Paperless leg state (Document.paperless_state). NULL = the
# Paperless step was never attempted for this row. "pending"/"failed" are
# retryable (not paperless-done); only "done" terminates the leg — it covers a
# successful file, a Paperless duplicate-marker reject (D10, the doc is already
# there), and the to_paperless-disabled skip.
PAPERLESS_STATE_PENDING = "pending"
PAPERLESS_STATE_DONE = "done"
PAPERLESS_STATE_FAILED = "failed"


# Chunk Type Constants
CHUNK_TYPE_PARAGRAPH = "paragraph"
CHUNK_TYPE_TABLE = "table"
CHUNK_TYPE_CODE = "code"
CHUNK_TYPE_FORMULA = "formula"
CHUNK_TYPE_HEADING = "heading"
CHUNK_TYPE_LIST = "list"
CHUNK_TYPE_IMAGE_CAPTION = "image_caption"

CHUNK_TYPES = [
    CHUNK_TYPE_PARAGRAPH,
    CHUNK_TYPE_TABLE,
    CHUNK_TYPE_CODE,
    CHUNK_TYPE_FORMULA,
    CHUNK_TYPE_HEADING,
    CHUNK_TYPE_LIST,
    CHUNK_TYPE_IMAGE_CAPTION,
]


# =============================================================================
# Authentication & Authorization Models (RPBAC)
# =============================================================================

class Role(Base):
    """
    User role with associated permissions.

    Roles define a set of permissions that can be assigned to users.
    System roles (is_system=True) cannot be deleted.
    """
    __tablename__ = "roles"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(50), unique=True, nullable=False, index=True)
    description = Column(String(255), nullable=True)

    # Permissions as JSON array of permission strings
    # Example: ["ha.full", "kb.shared", "cam.view", "chat.own"]
    permissions = Column(JSON, default=list, nullable=False)

    # System roles cannot be deleted
    is_system = Column(Boolean, default=False, nullable=False)

    # Priority for conflict resolution (lower = higher priority)
    # Admin=10, Familie=50, Gast=90, new roles=100
    priority = Column(Integer, default=100, nullable=False, server_default="100")

    # Timestamps
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    # Relationships
    users = relationship("User", back_populates="role")

    def has_permission(self, permission: str) -> bool:
        """Check if this role has a specific permission."""
        from models.permissions import Permission, has_permission
        try:
            perm = Permission(permission)
            return has_permission(self.permissions or [], perm)
        except ValueError:
            return permission in (self.permissions or [])



class User(Base):
    """
    User account for authentication and authorization.

    Users are assigned a role which determines their permissions.
    Users can optionally be linked to a Speaker for voice authentication.
    """
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(100), unique=True, nullable=False, index=True)
    first_name = Column(String(100), nullable=True)
    last_name = Column(String(100), nullable=True)
    email = Column(String(255), unique=True, nullable=True, index=True)
    password_hash = Column(String(255), nullable=False)

    # Role assignment
    role_id = Column(Integer, ForeignKey("roles.id"), nullable=False, index=True)

    # Account status
    is_active = Column(Boolean, default=True, nullable=False)
    must_change_password = Column(Boolean, default=False, nullable=False, server_default="false")
    # A DEVICE account, not a person (household auth-on cutover, D-4b): the
    # identity an unrecognised satellite voice or the kiosk display runs as.
    # It may READ (its memberships decide how far) and act within its role, but
    # it must never accumulate a person's traces: no memory extraction, no
    # presence booking, and a recognised speaker replaces it inside the turn.
    # Nothing keys on the username — the flag is the contract.
    is_device_account = Column(Boolean, default=False, nullable=False, server_default="false")
    # Further names an admin maintains for the addressee rule (#1850,
    # services/document_addressee.py): a married name, a spelling an issuer
    # uses, or a household form like "Familie Muster". Matched normalised and
    # exact, exactly like first + last name. Never inferred from the surname.
    # Migration pc20261220b.
    addressee_aliases = Column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=False, default=list, server_default="[]",
    )
    # 🛑 Consent per person, not configuration. An ECAPA voiceprint is biometric
    # data (Art. 9 GDPR); the fact that a LOGIN requires it cannot be
    # decided for anybody by somebody else. Default `false`, individually
    # revocable. `speaker_id` is NOT suitable for it: that link was created
    # for speaker recognition, not as consent to log in.
    #
    # With the flag on, `/auth/login` issues NO tokens but a one-shot ticket
    # (`services/voice_second_factor_store`), and only `/auth/voice` checks the
    # voice 1:1 against the linked profile and mints the tokens. There is NO
    # fallback to the password alone -- recovery means an administrator turning
    # this flag off.
    voice_second_factor_enabled = Column(
        Boolean, default=False, nullable=False, server_default="false"
    )

    # Session-revocation epoch (security audit H3/H4). Access + refresh JWTs carry
    # the user's token_epoch as an `epoch` claim; get_current_user / the refresh
    # route reject a token whose epoch is older than this value. Bumping it (on
    # password change, or an admin "revoke all sessions") instantly invalidates
    # every outstanding token for the user. Default 0; existing tokens without the
    # claim read as 0, so 0 >= 0 keeps them valid until natural expiry.
    token_epoch = Column(Integer, nullable=False, default=0, server_default="0")

    # User preferences
    preferred_language = Column(String(10), default="de", nullable=False)
    media_follow_enabled = Column(Boolean, default=True, nullable=False, server_default="true")
    personality_style = Column(String(20), default="freundlich", nullable=False, server_default="freundlich")
    personality_prompt = Column(Text, nullable=True)  # Free-text personality fine-tuning
    # Telephony Phase 4 (#1683): the user's OWN number Renfield may call ("ruf mich an"),
    # E.164, set only after a code call to it was confirmed; NULL = no calls.
    call_number = Column(String(20), nullable=True)
    call_number_verified_at = Column(DateTime, nullable=True)

    # Cold-start counter for the Paperless LLM-metadata confirm flow.
    # Increments on each successful upload that went through the confirm
    # step; once >= N (10), the confirm is skipped and extraction runs
    # silently. See docs/design/paperless-llm-metadata.md § 5.
    paperless_confirms_used = Column(Integer, nullable=False, default=0, server_default="0")

    # Optional link to Speaker for voice authentication
    speaker_id = Column(Integer, ForeignKey("speakers.id", ondelete="SET NULL"), nullable=True, unique=True)

    # Timestamps
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)
    last_login = Column(DateTime, nullable=True)

    # Relationships
    role = relationship("Role", back_populates="users")
    speaker = relationship("Speaker", back_populates="user", foreign_keys=[speaker_id])

    # Owned resources (will be added as relationships are defined)
    knowledge_bases = relationship("KnowledgeBase", back_populates="owner", foreign_keys="KnowledgeBase.owner_id")
    conversations = relationship("Conversation", back_populates="user", foreign_keys="Conversation.user_id")

    def has_permission(self, permission: str) -> bool:
        """Check if this user has a specific permission via their role."""
        if not self.role:
            return False
        return self.role.has_permission(permission)

    def get_permissions(self) -> list:
        """Get all permissions for this user."""
        if not self.role:
            return []
        return self.role.permissions or []



# =============================================================================
# Knowledge Base Permission Levels — circles v1 retired the per-KB
# `kb_permissions` table; per-resource grants now live in AtomExplicitGrant
# (chunk-level). These string constants stay because route validators and
# the kb_shares_service helper still reference them.
# =============================================================================

KB_PERM_READ = "read"
KB_PERM_WRITE = "write"
KB_PERM_ADMIN = "admin"

KB_PERMISSION_LEVELS = [KB_PERM_READ, KB_PERM_WRITE, KB_PERM_ADMIN]


class KBShare(Base):
    """A knowledge base shared with one user — the source of truth for the share.

    Read at QUERY TIME: the document filters in ``services/circle_sql.py`` and
    ``CircleResolver.can_access_atom`` let the grantee read every document whose
    ``knowledge_base_id`` is ``kb_id`` — including documents added (or moved in)
    after the share was made. The document atom's owner stays the KB owner.

    ``permission_level`` drives the KB route ACL (who may upload into / manage the
    KB); retrieval does not look at the level (any share = read).

    Before this table existed a share was ONLY its per-document
    ``atom_explicit_grants`` rows, so sharing an empty KB stored nothing and a
    later document was never covered. Those rows are kept and still open their
    documents, but the KB level comes ONLY from this table (#1446);
    ``bin/backfill_kb_shares.py`` derives the missing ``kb_shares`` rows from them
    (never for pairs that look moved — those need the owner).
    """
    __tablename__ = "kb_shares"

    kb_id = Column(
        Integer, ForeignKey("knowledge_bases.id", ondelete="CASCADE"), primary_key=True
    )
    # No ON DELETE on the user FKs, like atom_explicit_grants: deleting a user who
    # still holds shares is refused by the database (see api/routes/users.py).
    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    permission_level = Column(String(16), nullable=False, default=KB_PERM_READ)
    granted_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    granted_at = Column(DateTime, nullable=False, default=_utcnow)
    # Deleting (documents, the KB) is NOT implied by any level: the KB owner (or
    # kb.all) grants it per share (pc20261102). Only they may set or clear it.
    can_delete = Column(Boolean, nullable=False, default=False, server_default="false")

    __table_args__ = (
        Index("idx_kb_shares_user", "user_id"),
    )


# =============================================================================
# System Settings (Key-Value Store)
# =============================================================================

class SystemSetting(Base):
    """
    Key-Value Store for runtime system settings.

    Used for settings that can be changed at runtime without restarting
    the server, like wake word configuration.

    Keys follow a namespace pattern: "category.setting_name"
    Values are stored as JSON strings for type flexibility.
    """
    __tablename__ = "system_settings"

    key = Column(String(100), primary_key=True)
    value = Column(Text, nullable=False)  # JSON-encoded value
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)
    updated_by = Column(Integer, ForeignKey("users.id"), nullable=True)

    # Relationship to user who last updated
    updater = relationship("User", foreign_keys=[updated_by])


# ==========================================================================
# Intent Correction Feedback
# ==========================================================================

class IntentCorrection(Base):
    """
    Stores user corrections for wrong intent classifications, agent tool choices,
    and complexity detection. Embeddings enable semantic similarity search for
    few-shot prompt injection — the system learns from its mistakes.

    feedback_type:
      - "intent": Wrong intent classification (Single-Intent path)
      - "agent_tool": Wrong tool choice in Agent Loop
      - "complexity": Wrong simple/complex classification
    """
    __tablename__ = "intent_corrections"

    id = Column(Integer, primary_key=True, index=True)
    message_text = Column(Text, nullable=False)
    feedback_type = Column(String(20), nullable=False, index=True)
    original_value = Column(String(100), nullable=False)
    corrected_value = Column(String(100), nullable=False)
    embedding = Column(
        Vector(EMBEDDING_DIMENSION) if PGVECTOR_AVAILABLE else Text,
        nullable=True
    )
    context = Column(JSON, nullable=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    created_at = Column(DateTime, default=_utcnow)

    user = relationship("User", foreign_keys=[user_id])


# ==========================================================================
# Proactive Notifications
# ==========================================================================

# Notification Status Constants
NOTIFICATION_PENDING = "pending"
NOTIFICATION_DELIVERED = "delivered"
NOTIFICATION_ACKNOWLEDGED = "acknowledged"
NOTIFICATION_DISMISSED = "dismissed"

NOTIFICATION_STATUSES = [
    NOTIFICATION_PENDING,
    NOTIFICATION_DELIVERED,
    NOTIFICATION_ACKNOWLEDGED,
    NOTIFICATION_DISMISSED,
]

# Notification Urgency Constants
URGENCY_CRITICAL = "critical"
URGENCY_INFO = "info"
URGENCY_LOW = "low"

URGENCY_LEVELS = [URGENCY_CRITICAL, URGENCY_INFO, URGENCY_LOW]


class Notification(Base):
    """
    Proactive notifications — received via webhook (e.g. from HA automations),
    stored in the database and delivered to connected devices (WS + TTS).
    """
    __tablename__ = "notifications"

    id = Column(Integer, primary_key=True, index=True)
    event_type = Column(String(100), nullable=False, index=True)
    title = Column(String(255), nullable=False)
    message = Column(Text, nullable=False)
    urgency = Column(String(20), default=URGENCY_INFO)
    # room_id is a loose reference to ha_glue.rooms.id — no ForeignKey constraint
    # so that platform-only deployments (without the ha_glue schema) can still
    # create this table. Ha-glue code that needs the Room object does a runtime
    # lookup via the hook system instead of a SQLAlchemy relationship.
    room_id = Column(Integer, nullable=True, index=True)
    room_name = Column(String(100), nullable=True)
    source = Column(String(50), default="ha_automation")
    source_data = Column(JSON, nullable=True)
    status = Column(String(20), default=NOTIFICATION_PENDING, index=True)
    delivered_to = Column(JSON, nullable=True)
    acknowledged_by = Column(String(100), nullable=True)
    tts_delivered = Column(Boolean, default=False)
    dedup_key = Column(String(255), nullable=True, index=True)
    created_at = Column(DateTime, default=_utcnow, index=True)
    delivered_at = Column(DateTime, nullable=True)
    acknowledged_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)

    # Phase 2: Intelligence columns
    embedding = Column(
        Vector(EMBEDDING_DIMENSION) if PGVECTOR_AVAILABLE else Text,
        nullable=True,
    )
    enriched = Column(Boolean, default=False)
    original_message = Column(Text, nullable=True)
    urgency_auto = Column(Boolean, default=False)

    # Privacy-aware TTS delivery
    privacy = Column(String(20), default="public")
    target_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)

    # Relationships — room relationship removed (layering rule: platform
    # must not depend on ha_glue). Use the hook system to resolve room_id
    # to a Room object when ha_glue is loaded.
    target_user = relationship("User", foreign_keys=[target_user_id])


VOICEMAIL_PENDING = "pending"
VOICEMAIL_DONE = "done"
VOICEMAIL_FAILED = "failed"


class TelephonyVoicemail(Base):
    """A transcript job for one voicemail (#1669, docs/design/voicemail-transcript.md).

    ``recording`` is the gateway's opaque basename, never a path. The transcript
    itself is NOT stored here -- it lives only in the voicemail notification rows.
    ``call_id`` is unique: a replayed event (gateway restart) makes no second job."""
    __tablename__ = "telephony_voicemails"

    id = Column(Integer, primary_key=True)
    call_id = Column(String(64), nullable=False, unique=True)
    recording = Column(String(64), nullable=False)
    # server_default = the migration's, so a fresh install (create_all) builds the same table.
    status = Column(String(16), nullable=False, default=VOICEMAIL_PENDING, server_default=VOICEMAIL_PENDING)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at = Column(DateTime, nullable=False, default=_utcnow, server_default=sa_text("now()"))
    created_at = Column(DateTime, nullable=False, default=_utcnow, server_default=sa_text("now()"))
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow, server_default=sa_text("now()"))

    __table_args__ = (Index("ix_telephony_voicemails_due", "status", "next_attempt_at"),)


class TelephonyFax(Base):
    """A filing job for one received fax (#1677, Telefonie Phase 3).

    ``fax`` is the gateway's opaque basename (``GET /v1/faxes/<fax>``), never a
    path. ``caller``/``did``/``pages`` are kept for the owner's notification once
    the fax is filed; the PDF itself lives in the document pipeline, never here.
    ``call_id`` is unique: a replayed event (gateway restart) makes no second job.
    Statuses: the ``VOICEMAIL_*`` constants (pending / done / failed)."""
    __tablename__ = "telephony_faxes"

    id = Column(Integer, primary_key=True)
    call_id = Column(String(64), nullable=False, unique=True)
    fax = Column(String(64), nullable=False)
    caller = Column(String(32), nullable=True)
    did = Column(String(32), nullable=True)
    pages = Column(Integer, nullable=False, default=0, server_default="0")
    document_id = Column(Integer, nullable=True)  # the filed Document, for reference only
    status = Column(String(16), nullable=False, default=VOICEMAIL_PENDING, server_default=VOICEMAIL_PENDING)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at = Column(DateTime, nullable=False, default=_utcnow, server_default=sa_text("now()"))
    created_at = Column(DateTime, nullable=False, default=_utcnow, server_default=sa_text("now()"))
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow, server_default=sa_text("now()"))

    __table_args__ = (Index("ix_telephony_faxes_due", "status", "next_attempt_at"),)


class TelephonyCall(Base):
    """A call Renfield answered itself (#1696, Telefonie Phase 5).

    ``note`` = {name, reason, callback} as the caller stated it (cleaned, unverified);
    ``transcript`` = [{"s": "caller" | "renfield", "t": text}, ...]. Third-party words:
    never embedded, never in memory/KG/RAG, shown only on the call page and in the
    confidential notification. Deleted at ``expires_at`` (TELEPHONY_AGENT_RETENTION_DAYS).
    No audio, no voiceprint is ever stored. ``call_id`` is unique: one row per call."""
    __tablename__ = "telephony_calls"

    id = Column(Integer, primary_key=True)
    call_id = Column(String(64), nullable=False, unique=True)
    line = Column(String(32), nullable=True)      # the called number (E.164)
    caller = Column(String(32), nullable=True)    # the caller's number (E.164) or "anonymous"
    started_at = Column(DateTime, nullable=False, default=_utcnow, server_default=sa_text("now()"))
    ended_at = Column(DateTime, nullable=True)
    end_reason = Column(String(24), nullable=True)
    note = Column(JSON, nullable=True)
    transcript = Column(JSON, nullable=False, default=list, server_default=sa_text("'[]'::json"))
    expires_at = Column(DateTime, nullable=False)

    __table_args__ = (Index("ix_telephony_calls_expires_at", "expires_at"),)


class NotificationSuppression(Base):
    """
    Feedback learning: a user suppresses similar notifications.
    Stores the event pattern plus an embedding, for semantic matching.
    """
    __tablename__ = "notification_suppressions"

    id = Column(Integer, primary_key=True, index=True)
    event_pattern = Column(String(255), nullable=False, index=True)
    embedding = Column(
        Vector(EMBEDDING_DIMENSION) if PGVECTOR_AVAILABLE else Text,
        nullable=True,
    )
    # Provenance only. SET NULL: an expired notification is deleted (hourly
    # cleanup), the suppression learned from it must stay (#1585).
    source_notification_id = Column(Integer, ForeignKey("notifications.id", ondelete="SET NULL"), nullable=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    reason = Column(String(255), nullable=True)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=_utcnow)

    source_notification = relationship("Notification", foreign_keys=[source_notification_id])
    user = relationship("User", foreign_keys=[user_id])


# Reminder Status Constants
REMINDER_PENDING = "pending"
REMINDER_FIRED = "fired"
REMINDER_CHANNEL_CALL = "call"  # reminders.delivery_channel: ring the owner's confirmed number (#1683)
REMINDER_CANCELLED = "cancelled"


class Reminder(Base):
    """
    Timer-based reminders ("in 30 Minuten", "um 18:00").
    """
    __tablename__ = "reminders"

    id = Column(Integer, primary_key=True, index=True)
    message = Column(Text, nullable=False)
    trigger_at = Column(DateTime, nullable=False, index=True)
    # room_id is a loose reference to ha_glue.rooms.id — see the Notification
    # class for the rationale (no ForeignKey, no relationship).
    room_id = Column(Integer, nullable=True)
    room_name = Column(String(100), nullable=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    session_id = Column(String(255), nullable=True)
    status = Column(String(20), default=REMINDER_PENDING)
    # The notification this reminder produced when it fired. SET NULL: the
    # hourly cleanup deletes it once expired, the reminder stays (#1585).
    notification_id = Column(Integer, ForeignKey("notifications.id", ondelete="SET NULL"), nullable=True)
    # NULL = notification (as always); "call" = ring the owner, notification as fallback (#1683).
    delivery_channel = Column(String(20), nullable=True)
    created_at = Column(DateTime, default=_utcnow)
    fired_at = Column(DateTime, nullable=True)

    user = relationship("User", foreign_keys=[user_id])
    notification = relationship("Notification", foreign_keys=[notification_id])


# ==========================================================================
# Scheduled Tasks (#1137 — DB-defined, UI-managed recurring jobs)
# ==========================================================================

# schedule_kind values
SCHEDULE_KIND_INTERVAL = "interval"
SCHEDULE_KIND_CRON = "cron"

# last_status values
SCHEDULED_TASK_STATUS_OK = "ok"
SCHEDULED_TASK_STATUS_ERROR = "error"
SCHEDULED_TASK_STATUS_SKIPPED = "skipped"  # lock held / unknown handler


class ScheduledTask(Base):
    """A DB-defined recurring job (docs/design/scheduled-tasks.md).

    Run by the single engine loop (``services/scheduled_tasks/engine.py``): each
    tick selects enabled rows due within their ``[start_at, end_at]`` window and
    spawns each as its own asyncio.Task. ``handler_key`` resolves against the code
    registry (``services/scheduled_tasks/registry.py``); ``params`` is passed to
    the handler. Naming avoids the ``Task``/``tasks`` (agent queue) collision.
    """
    __tablename__ = "scheduled_tasks"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    # UNIQUE — the seed/idempotency key (ensure_builtin_tasks ON CONFLICT (name)).
    name = Column(String(255), nullable=False, unique=True)
    handler_key = Column(String(100), nullable=False)

    # "interval" | "cron"
    schedule_kind = Column(String(20), nullable=False, default=SCHEDULE_KIND_INTERVAL)
    interval_seconds = Column(Integer, nullable=True)   # for schedule_kind=interval
    cron_expr = Column(String(120), nullable=True)      # for schedule_kind=cron

    # handler arguments (validated per-handler on write). cross-dialect JSONB.
    params = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=False, default=dict, server_default="{}")

    enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    # force a run at startup regardless of the persisted next_run_at (#678 fix).
    run_at_boot = Column(Boolean, nullable=False, default=False, server_default="false")

    start_at = Column(DateTime, nullable=True)
    end_at = Column(DateTime, nullable=True)

    # engine-computed; the due-selection index target.
    next_run_at = Column(DateTime, nullable=True, index=True)
    last_run_at = Column(DateTime, nullable=True)
    last_status = Column(String(20), nullable=True)  # ok | error | skipped
    last_error = Column(Text, nullable=True)
    last_duration_ms = Column(Integer, nullable=True)

    # Failure-streak alerting (A2, migration pc20260912_taskalert). The last_*
    # columns above keep only the MOST RECENT run, which is why 50 consecutive
    # failures could pass unnoticed. consecutive_error_count is reset to 0 by any
    # non-error run, so it measures a streak; error_alerted_at records that the
    # owner admin was already told about THIS streak and is durable on purpose —
    # the in-process ops_alert ledger is re-armed by a restart, which a
    # crash-looping pod would turn into an alert per boot.
    consecutive_error_count = Column(Integer, nullable=False, default=0, server_default="0")
    error_alerted_at = Column(DateTime, nullable=True)

    # built-ins are edit-not-delete; custom tasks are deletable.
    is_builtin = Column(Boolean, nullable=False, default=False, server_default="false")

    created_at = Column(DateTime, nullable=False, default=_utcnow, server_default=sa_text("now()"))
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow, server_default=sa_text("now()"))

    runs = relationship("ScheduledTaskRun", back_populates="task", cascade="all, delete-orphan")


class ScheduledTaskRun(Base):
    """One execution of a ScheduledTask — the per-run audit trail the admin UI
    shows as the "log" of each scheduled run. The engine writes one row per run
    and prunes to the newest ``scheduled_tasks_run_history_limit`` per task."""
    __tablename__ = "scheduled_task_runs"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    # No single-column index=True: the composite ix_scheduled_task_runs_task_started
    # (below) covers task_id-prefix lookups, and the migration creates only that —
    # keep create_all + Alembic in lockstep.
    task_id = Column(Integer, ForeignKey("scheduled_tasks.id", ondelete="CASCADE"), nullable=False)
    started_at = Column(DateTime, nullable=False)
    finished_at = Column(DateTime, nullable=True)
    status = Column(String(20), nullable=False)  # ok | error | skipped
    duration_ms = Column(Integer, nullable=True)
    # the handler's return string (e.g. "deleted=200 remaining=1852") or skip reason
    detail = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=_utcnow, server_default=sa_text("now()"))

    task = relationship("ScheduledTask", back_populates="runs")

    __table_args__ = (
        Index("ix_scheduled_task_runs_task_started", "task_id", "started_at"),
    )


# ==========================================================================
# Conversation Memory (Long-term)
# ==========================================================================

# Memory Category Constants
MEMORY_CATEGORY_PREFERENCE = "preference"   # User preferences ("Ich mag Jazz")
MEMORY_CATEGORY_FACT = "fact"               # Personal facts ("Mein Hund heißt Bello")
MEMORY_CATEGORY_CONTEXT = "context"         # Ephemeral context (decays over time)
MEMORY_CATEGORY_INSTRUCTION = "instruction" # Standing instructions ("Sprich mich mit Du an")
MEMORY_CATEGORY_PROCEDURAL = "procedural"   # Behavioral rules ("always answer in German")

MEMORY_CATEGORIES = [
    MEMORY_CATEGORY_PREFERENCE,
    MEMORY_CATEGORY_FACT,
    MEMORY_CATEGORY_CONTEXT,
    MEMORY_CATEGORY_INSTRUCTION,
    MEMORY_CATEGORY_PROCEDURAL,
]

# Memory Source Constants
MEMORY_SOURCE_USER_STATED = "user_stated"       # Explicitly told by user
MEMORY_SOURCE_LLM_INFERRED = "llm_inferred"     # Extracted by LLM from conversation
MEMORY_SOURCE_SYSTEM = "system_confirmed"        # Confirmed by system (e.g. from tool data)

MEMORY_SOURCES = [
    MEMORY_SOURCE_USER_STATED,
    MEMORY_SOURCE_LLM_INFERRED,
    MEMORY_SOURCE_SYSTEM,
]

# Memory Scope Constants
MEMORY_SCOPE_USER = "user"       # Visible only to the owning user
MEMORY_SCOPE_TEAM = "team"       # Visible to team members
MEMORY_SCOPE_GLOBAL = "global"   # Visible to all users


class ConversationMemory(Base):
    """
    Long-term memory extracted from conversations.

    Stores facts, preferences, instructions, and context that the assistant
    should remember across sessions. Uses pgvector embeddings for semantic
    retrieval of relevant memories.
    """
    __tablename__ = "conversation_memories"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    content = Column(Text, nullable=False)
    category = Column(String(20), nullable=False, default=MEMORY_CATEGORY_FACT, index=True)

    # Source tracking
    source_session_id = Column(String(255), nullable=True, index=True)
    source_message_id = Column(Integer, ForeignKey("messages.id", ondelete="SET NULL"), nullable=True)
    source = Column(String(20), nullable=False, default=MEMORY_SOURCE_LLM_INFERRED)  # user_stated / llm_inferred / system_confirmed

    # Scoping
    scope = Column(String(10), nullable=False, default=MEMORY_SCOPE_USER)  # user / team / global
    team_id = Column(String(100), nullable=True)  # Team identifier for team-scoped memories

    # Confidence and behavioral triggers
    confidence = Column(Float, nullable=False, default=1.0)  # Decays for unaccessed llm_inferred
    trigger_pattern = Column(String(255), nullable=True)  # Regex for procedural memory activation

    # Embedding for semantic search
    embedding = Column(
        Vector(EMBEDDING_DIMENSION) if PGVECTOR_AVAILABLE else Text,
        nullable=True
    )

    # Importance and lifecycle
    importance = Column(Float, default=0.5)
    expires_at = Column(DateTime, nullable=True)
    access_count = Column(Integer, default=0)
    last_accessed_at = Column(DateTime, nullable=True)
    is_active = Column(Boolean, default=True, index=True)

    # Circles v1: FK to atoms registry + denormalized circle_tier for SQL filter perf.
    # Back-fill from scope='user'->0(self), 'team'->2(household), 'global'->4(public)
    # in pc20260420_circles_v1 migration. team_id remains on the row (parked for v2
    # named-circles per Finding 1.2C).
    atom_id = Column(String(36), ForeignKey("atoms.atom_id", ondelete="CASCADE"), nullable=True)
    circle_tier = Column(Integer, nullable=False, default=0)

    # --- Structured Memory (Phase 0/D9): subject attribution ---
    # WHO the fact is ABOUT (a named person -> their entity), distinct from
    # user_id (the OWNER) and from the speaker. Closes the
    # flat-memory conflation bug: retrieval can subject-filter instead of
    # relying on embedding neighborhood. subject_entity_id links to the
    # canonical KG entity when one resolves; subject_name carries the raw
    # name even when no entity exists yet (e.g. a not-yet-seen person).
    subject_entity_id = Column(
        Integer, ForeignKey("kg_entities.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    subject_name = Column(String(255), nullable=True, index=True)

    # Full-text search vector (Postgres GENERATED STORED column from
    # pc20260528). READ-ONLY from the app side — Postgres maintains it
    # via the multilingual union in services.fts_languages.
    #
    # Why not a SQLAlchemy `Computed(...)` clause: sqlite rejects
    # `to_tsvector` in generated columns ("non-deterministic functions
    # prohibited") even though sqlite stubs the type as text. The
    # dialect-conditional alternative (custom @compiles directive) is
    # more machinery than the migration-only contract requires.
    #
    # Contract: the GENERATED column is owned by alembic, not by
    # create_all. Dev-DB bootstrap via `Base.metadata.create_all`
    # produces a plain nullable TSVECTOR column initially; the
    # pc20260528 migration then DROPs that column unconditionally and
    # re-ADDs it as GENERATED (safe because the column is fully
    # derived from `content` — Postgres repopulates it for every row).
    # Pure-create_all setups with no migrations would have the column
    # silently NULL post-insert and the lexical retriever would
    # return 0 results; the migration is the only supported path to
    # a working lexical retriever.
    #
    # FetchedValue() tells SQLAlchemy to exclude this column from ORM
    # INSERT/UPDATE statements — without it, INSERTs would emit
    # `search_vector = NULL` and Postgres would raise
    # `cannot insert a non-DEFAULT value into column "search_vector"`
    # because the column is GENERATED. Sqlite ignores the marker (it's
    # Postgres-only semantic) so the existing sqlite-shimmed unit tests
    # are unaffected.
    search_vector = Column(TSVECTOR, FetchedValue(), nullable=True)

    # Timestamps
    created_at = Column(DateTime, default=_utcnow)

    # Relationships
    user = relationship("User", foreign_keys=[user_id])
    source_message = relationship("Message", foreign_keys=[source_message_id])


class EpisodicMemory(Base):
    """
    Episodic memory — records of past interactions (what happened, when, with what tools).

    Created automatically after each agent interaction. Used for contextual recall
    ("last time you asked about release X...") and batch-summarized into semantic
    facts when episode count exceeds threshold.
    """
    __tablename__ = "episodic_memories"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    session_id = Column(String(255), nullable=True, index=True)

    # Episode content
    summary = Column(Text, nullable=False)          # Human-readable summary of what happened
    topic = Column(String(50), nullable=True, index=True)  # Domain topic (release_status, jira_search, etc.)
    entities = Column(JSON, nullable=True)           # {release_id: "...", jira_key: "...", ...}
    tools_used = Column(JSON, nullable=True)         # ["mcp.release.get_release", "mcp.jira.search"]
    outcome = Column(String(20), nullable=True)      # "success" / "error" / "no_result"

    # Embedding for semantic search
    embedding = Column(
        Vector(EMBEDDING_DIMENSION) if PGVECTOR_AVAILABLE else Text,
        nullable=True
    )

    # Importance and lifecycle
    importance = Column(Float, default=0.5)
    access_count = Column(Integer, default=0)
    last_accessed_at = Column(DateTime, nullable=True)
    is_active = Column(Boolean, default=True, index=True)

    # Timestamps
    created_at = Column(DateTime, default=_utcnow)

    __table_args__ = (
        Index('ix_episodic_user_active', 'user_id', 'is_active'),
        Index('ix_episodic_user_topic', 'user_id', 'topic'),
    )

    user = relationship("User", foreign_keys=[user_id])


# ProceduralSkill / Atom-type discriminators — defined here (in front of
# the ORM classes that reference them as Column defaults) instead of at
# the file's tail-end constant block. Column(default=X) evaluates X at
# class-construction time, so the constants must exist before the class
# body runs. The tier integers + ATOM_TYPE_* + SKILL_SOURCE_* tables at
# the bottom of this file are the canonical exports — these forward-
# declarations are kept in sync with them and re-asserted below.
SKILL_SOURCE_AUTO_EXTRACTED = "auto_extracted"
SKILL_SOURCE_SEED = "seed"
SKILL_SOURCE_USER_CREATED = "user_created"

# Skill lifecycle (v2.10 — replaces is_active/pinned booleans).
# State machine:
#     [draft] --approve--> [approved]      seed/user_created skills land here
#        |                    |            directly; auto_extracted lands in
#        | reject             | archive    [draft] for human review.
#        v                    v
#     [rejected] <--reopen--> [archived]   reopen returns to [draft].
#
# Only [approved] participates in agent retrieval. [draft] surfaces in the
# admin Skills Inbox. [rejected] and [archived] are excluded from retrieval
# but kept for audit + the would-have-injected shadow query.
SKILL_STATUS_DRAFT = "draft"
SKILL_STATUS_APPROVED = "approved"
SKILL_STATUS_REJECTED = "rejected"
SKILL_STATUS_ARCHIVED = "archived"
SKILL_STATUSES = [
    SKILL_STATUS_DRAFT,
    SKILL_STATUS_APPROVED,
    SKILL_STATUS_REJECTED,
    SKILL_STATUS_ARCHIVED,
]


class ProceduralSkill(Base):
    """
    Procedural skill — agent-learned how-to recipe for a class of tasks.

    Self-learning Phase 1: the agent extracts a Skill after a complex turn
    (≥ ``settings.skill_extract_min_tool_calls`` successful tool calls).
    On a future similar request, the SkillService retrieves the top-K
    similar skills by embedding cosine and injects them into the agent
    prompt as procedural memory (parallel to how memory_context and
    tool_corrections are injected today).

    Lifecycle:
      - source="auto_extracted": created by SkillExtractor after a turn.
      - source="seed":           loaded from src/backend/seed_skills/*.md
                                  at boot. user_id=NULL, circle_tier=4 (public).
                                  Bypasses the atom registry (no per-user owner).
      - source="user_created":   authored via /api/skills.
      - success_count / failure_count: bumped by the agent loop based on
        the outcome of a turn that used the skill. Used by the curator
        (Phase 4) to merge / archive / demote.

    Circles:
      atom_id is nullable. Auto-extracted and user-created skills register
      with AtomService.upsert_atom (atom_type=procedural_skill) and get a
      real atom_id + per-user policy. Seeds bypass the atom registry —
      circle_tier=4 means "visible to everyone", retrieval treats the NULL
      user_id as "system-owned, no access check needed".
    """
    __tablename__ = "procedural_skills"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    # NO delete rule, on purpose: deleting a user who still owns a skill is
    # refused (409, `delete_user`). SET NULL would make the skill ownerless, and
    # an ownerless row is what retrieval treats as a system seed
    # (pc20261119_fk_rules_to_model, #1588).
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    title = Column(String(255), nullable=False)
    body_md = Column(Text, nullable=False)
    trigger_examples = Column(JSON, nullable=False, default=list)
    tool_sequence = Column(JSON, nullable=False, default=list)

    source = Column(String(20), nullable=False, default=SKILL_SOURCE_AUTO_EXTRACTED)
    learned_from_conversation_id = Column(
        Integer, ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True
    )
    version = Column(Integer, nullable=False, default=1)

    success_count = Column(Integer, nullable=False, default=0)
    failure_count = Column(Integer, nullable=False, default=0)
    last_used_at = Column(DateTime, nullable=True)
    # Lifecycle. See SKILL_STATUS_* constants + the ASCII diagram above.
    status = Column(
        String(20),
        nullable=False,
        default=SKILL_STATUS_DRAFT,
    )
    # Owner can pin an approved skill so the curator's stale-archive job
    # never touches it. Pin is orthogonal to status — only meaningful for
    # status='approved' rows.
    pinned = Column(Boolean, nullable=False, default=False)

    embedding = Column(
        Vector(EMBEDDING_DIMENSION) if PGVECTOR_AVAILABLE else Text,
        nullable=True,
    )

    atom_id = Column(
        String(36),
        ForeignKey("atoms.atom_id", ondelete="CASCADE"),
        nullable=True,
    )
    circle_tier = Column(Integer, nullable=False, default=0)

    # Curator audit trail (Phase 4). When the curator merges two
    # near-duplicate skills, the loser's row is kept (audit) with
    # is_active=False AND merged_into_id pointing at the winner. NULL on
    # all non-archived rows and on archived-but-not-merged rows
    # (e.g. auto-demoted by record_outcome).
    merged_into_id = Column(
        Integer,
        ForeignKey("procedural_skills.id", ondelete="SET NULL"),
        nullable=True,
    )

    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    user = relationship("User", foreign_keys=[user_id])
    learned_from = relationship(
        "Conversation", foreign_keys=[learned_from_conversation_id]
    )
    merged_into = relationship(
        "ProceduralSkill",
        foreign_keys=[merged_into_id],
        remote_side="ProceduralSkill.id",
    )


# AgentTrajectory.outcome discriminators.
TRAJECTORY_OUTCOME_SUCCESS = "success"        # final_answer + no error step
TRAJECTORY_OUTCOME_TOOL_FAIL = "tool_fail"    # tool steps had failures but eventually answered
TRAJECTORY_OUTCOME_ABORT = "abort"            # loop exhausted / circuit broken / timeout
TRAJECTORY_OUTCOME_USER_CORRECTED = "user_corrected"  # post-hoc correction via /api/feedback


class AgentTrajectory(Base):
    """
    Full trace of a single agent turn, captured for offline training data.

    Self-learning Phase 2: rather than just learning "did this skill help?"
    (success_count vs failure_count on ProceduralSkill), we keep the full
    {user message, tool calls, tool results, final answer, outcome} trace
    of every turn the agent runs. Exported as JSONL via /api/trajectories
    for downstream LoRA fine-tuning of the local chat / agent model.

    Retention is bounded by ``settings.trajectory_retention_days`` (default
    30); the cleanup scheduler in lifecycle.py deletes older rows unless
    ``flagged_for_retention=True`` (e.g., the turn produced an
    auto-extracted skill — we want to keep those forever as gold examples).

    Privacy: ``redacted_payload`` is left nullable in v1 because PII
    redaction is a Phase 4 concern. Producers populate ``raw_payload`` and
    callers MUST NOT export rows whose ``redacted_payload`` is NULL
    once Phase 4 lands.

    Schema is deliberately denormalized JSONB (one row per turn) rather
    than a relational join over messages + steps: the trace is the unit
    of training, and exporting JSONL is the only read path that matters.
    """
    __tablename__ = "agent_trajectories"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True)

    # The complete trace. Keys: user_message, system_role, steps[],
    # final_answer, lang, tools_available[]. See TrajectoryService.save
    # for the schema.
    raw_payload = Column(JSON, nullable=False)
    # PII-scrubbed export-ready payload. Phase 4 will populate this in a
    # follow-up scheduled job; v1 leaves it NULL.
    redacted_payload = Column(JSON, nullable=True)

    # Quick-filter fields denormalized out of raw_payload for indexed lookups.
    outcome = Column(String(20), nullable=False, default=TRAJECTORY_OUTCOME_SUCCESS)
    tool_count = Column(Integer, nullable=False, default=0)
    distinct_tool_count = Column(Integer, nullable=False, default=0)
    token_count = Column(Integer, nullable=True)  # input+output for the turn

    # Linkage to ProceduralSkill if this turn produced or used a skill.
    extracted_skill_id = Column(
        Integer, ForeignKey("procedural_skills.id", ondelete="SET NULL"), nullable=True
    )
    # IDs of injected skills (JSON list); used for offline skill-effectiveness analytics.
    used_skill_ids = Column(JSON, nullable=True)

    flagged_for_retention = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=_utcnow)

    __table_args__ = (
        Index("idx_trajectories_user_created", "user_id", "created_at"),
        Index("idx_trajectories_outcome_created", "outcome", "created_at"),
    )

    user = relationship("User", foreign_keys=[user_id])
    conversation = relationship("Conversation", foreign_keys=[conversation_id])
    extracted_skill = relationship("ProceduralSkill", foreign_keys=[extracted_skill_id])


class RoutingTrace(Base):
    """One agent-router decision, for the admin routing dashboard (#1524).

    Written by the platform's ``post_routing`` hook consumer
    (``services.routing_trace_service``) when ``routing_traces_enabled`` is on.
    Holds the FULL user message, so it is admin-only and purged after
    ``routing_traces_retention_days``; a deleted user takes their rows along.
    """
    __tablename__ = "routing_traces"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    message = Column(Text, nullable=False)
    domain = Column(String(64), nullable=False)
    sub_intent = Column(String(64), nullable=True)
    # role_hint | entity_id | continuity | semantic | llm | fallback
    layer = Column(String(20), nullable=False)
    confidence = Column(Float, nullable=True)
    entity_matches = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=_utcnow, nullable=False)

    __table_args__ = (
        Index("idx_routing_traces_created", "created_at"),
        Index("idx_routing_traces_domain_created", "domain", "created_at"),
    )


class VoiceTurnTrace(Base):
    """One content-free record of how a voice turn ended (#1613).

    Written by ``services.voice_turn_trace_service`` at the SESSION END when
    ``voice_turn_traces_enabled`` is on. Holds NO user, NO text and NO audio:
    ``device_key`` and ``room`` are device configuration, not a person.
    ``created_at`` is the end of the RECORDING (``audio_end``), ``finished_at``
    the later of the session end and the expected end of the answer's playback
    (TTS send time + WAV duration); without an ``audio_end`` both are the
    session end. Purged after ``voice_turn_traces_retention_days``.
    """
    __tablename__ = "voice_turn_traces"

    id = Column(Integer, primary_key=True)
    created_at = Column(DateTime, default=_utcnow, nullable=False)
    finished_at = Column(DateTime, default=_utcnow, nullable=False)
    # satellite | browser (the browser path is reserved for a later change)
    source = Column(String(16), nullable=False)
    device_key = Column(String(64), nullable=True)
    room = Column(String(64), nullable=True)
    # The device's turn-end reason, clamped to a fixed vocabulary ("other").
    reason = Column(String(32), nullable=False)
    audio_seconds = Column(Float, nullable=True)
    vad_speech_seen = Column(Boolean, nullable=True)
    # The same device was woken again after this recording ended and at most
    # 10 s after the answer finished playing (barge-ins included) -- a (noisy)
    # cut-off proxy.
    resumed = Column(Boolean, nullable=False, default=False, server_default=sa_text("false"))
    # Reserved for a later end-of-turn model score (Smart Turn, shadow only).
    turn_score = Column(Float, nullable=True)

    __table_args__ = (
        Index("idx_voice_turn_traces_created", "created_at"),
        Index("idx_voice_turn_traces_source_created", "source", "created_at"),
    )


class PushSubscription(Base):
    """One browser's Web Push subscription, bound to the user who created it (#79).

    The device IS the ``endpoint``: a push service issues one per browser
    install, so it is unique across the table. A second account subscribing on
    the same browser takes the row over -- the device then stops receiving the
    previous account's pushes. ``p256dh`` and ``auth`` are the browser's public
    key and shared secret for the payload encryption (RFC 8291); together with
    the endpoint they are only usable by a holder of the VAPID private key.
    A deleted user takes their subscriptions along.
    """
    __tablename__ = "push_subscriptions"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    endpoint = Column(Text, nullable=False)
    p256dh = Column(String(255), nullable=False)
    auth = Column(String(255), nullable=False)
    # The browser's User-Agent at subscribe time, so the owner can tell their
    # devices apart. Read from the request header, never from the body.
    device_label = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=_utcnow, nullable=False)

    __table_args__ = (
        Index("uq_push_subscriptions_endpoint", "endpoint", unique=True),
        Index("idx_push_subscriptions_user", "user_id"),
    )


class ToolOutcomeStat(Base):
    """
    Rolling success/failure counters per (user, tool) pair.

    Self-learning Phase 3: every ``tool_result`` step in the agent loop
    bumps either ``success_count`` or ``failure_count`` on the row keyed
    by (user_id, tool_name). At prompt-build time the agent reads the
    stats for the current asker and injects a ``{tool_health_warnings}``
    block when a tool's success rate has dropped below
    ``settings.tool_health_warn_success_rate`` AND it has been used at
    least ``settings.tool_health_warn_min_uses`` times — keeps the LLM
    from confidently picking a tool that's been broken in production.

    Stats are PER-USER (not global) so a permission-gated tool that's
    perfectly fine for Alice but always errors for Bob (who lacks the
    grant) doesn't pollute Alice's prompt.

    The ``last_failure_summary`` text helps the LLM disambiguate
    "this tool's broken for me right now" vs "this tool returns weird
    data shapes for this kind of query" without re-reading the full
    trace — one-sentence summary captured from the latest fail.
    """
    __tablename__ = "tool_outcome_stats"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    tool_name = Column(String(128), nullable=False)

    success_count = Column(Integer, nullable=False, default=0)
    failure_count = Column(Integer, nullable=False, default=0)
    last_used_at = Column(DateTime, nullable=True)
    last_failure_at = Column(DateTime, nullable=True)
    last_failure_summary = Column(Text, nullable=True)

    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "tool_name", name="uq_tool_outcome_user_tool"),
        Index("idx_tool_outcome_user_tool", "user_id", "tool_name"),
        # The SYSTEM bucket (BL-0233): rows with user_id NULL hold the counters of
        # anonymous turns (satellite/device turns with no identified speaker — most
        # household voice turns). Postgres treats NULLs as distinct in the UNIQUE
        # constraint above, so a NULL-keyed upsert could never match; this partial
        # unique index makes (tool_name) unique WITHIN the bucket and is the
        # conflict target the service upserts against.
        Index(
            "uq_tool_outcome_system_tool", "tool_name",
            unique=True,
            postgresql_where=sa_text("user_id IS NULL"),
            sqlite_where=sa_text("user_id IS NULL"),
        ),
    )

    user = relationship("User", foreign_keys=[user_id])


# SkillCuratorRun.run_type + status discriminators.
CURATOR_RUN_TYPE_SCHEDULED = "scheduled"
CURATOR_RUN_TYPE_MANUAL = "manual"
CURATOR_RUN_STATUS_RUNNING = "running"
CURATOR_RUN_STATUS_SUCCESS = "success"
CURATOR_RUN_STATUS_PARTIAL = "partial"
CURATOR_RUN_STATUS_FAILED = "failed"


class SkillCuratorRun(Base):
    """
    Audit row for one invocation of the skill curator job.

    Self-learning admin console (v2.10): the AdminCuratorPage shows a history
    of curator runs (scheduled + manual) with the counters needed to answer
    "is the curator actually doing anything useful right now?" The "Run Now"
    button on that page writes a row with run_type='manual' and
    triggered_by_user_id set; the scheduled invocation in lifecycle.py
    writes run_type='scheduled' and leaves triggered_by_user_id NULL.

    A row is created at start (status='running', finished_at NULL) and
    updated on completion. On crash the row is left in 'running' state —
    the admin page treats any 'running' row older than ~10 min as 'failed'
    in the UI so a stuck row doesn't masquerade as in-progress forever.
    """
    __tablename__ = "skill_curator_runs"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    started_at = Column(DateTime, default=_utcnow, nullable=False)
    finished_at = Column(DateTime, nullable=True)
    run_type = Column(String(20), nullable=False, default=CURATOR_RUN_TYPE_SCHEDULED)
    triggered_by_user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    status = Column(String(20), nullable=False, default=CURATOR_RUN_STATUS_RUNNING)
    skills_examined = Column(Integer, nullable=False, default=0)
    duplicate_pairs_found = Column(Integer, nullable=False, default=0)
    duplicate_pairs_merged = Column(Integer, nullable=False, default=0)
    stale_skills_archived = Column(Integer, nullable=False, default=0)
    duration_seconds = Column(Float, nullable=True)
    error_message = Column(Text, nullable=True)

    triggered_by = relationship("User", foreign_keys=[triggered_by_user_id])


class SkillWouldHaveInjectedLog(Base):
    """
    Shadow log: rows the retrieval *would* have returned if the draft-gate
    were not in place.

    During the v2.10 rollout, SkillService.find_similar() runs a dual query:
    the production retrieval filters to status='approved' only; a parallel
    shadow query relaxes the filter to also include draft/rejected/archived
    candidates. The shadow-only matches are logged here so we can measure
    how much recall the human-in-the-loop draft-gate costs in practice.

    After the rollout window (~30 days) this table can be truncated; it is
    not part of any production read path.
    """
    __tablename__ = "skill_would_have_injected_log"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    skill_id = Column(
        Integer,
        ForeignKey("procedural_skills.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    conversation_id = Column(
        Integer,
        ForeignKey("conversations.id", ondelete="SET NULL"),
        nullable=True,
    )
    similarity_score = Column(Float, nullable=False)
    # Snapshot of skill.status at the moment of the shadow query — so a
    # later approve/reject doesn't make the log row look like it
    # corresponds to a different gate decision.
    status_at_query = Column(String(20), nullable=False)
    created_at = Column(DateTime, default=_utcnow, nullable=False)

    skill = relationship("ProceduralSkill", foreign_keys=[skill_id])
    user = relationship("User", foreign_keys=[user_id])


# Memory History — Audit trail for memory modifications
MEMORY_ACTION_CREATED = "created"
MEMORY_ACTION_UPDATED = "updated"
MEMORY_ACTION_DELETED = "deleted"
MEMORY_ACTIONS = [MEMORY_ACTION_CREATED, MEMORY_ACTION_UPDATED, MEMORY_ACTION_DELETED]

MEMORY_CHANGED_BY_SYSTEM = "system"
MEMORY_CHANGED_BY_USER = "user"
MEMORY_CHANGED_BY_RESOLUTION = "contradiction_resolution"


# ==========================================================================
# Knowledge Graph (Entity-Relation Triples)
# ==========================================================================

# Entity Type Constants
KG_ENTITY_TYPES = ["person", "place", "organization", "thing", "event", "concept", "note"]

class KGEntity(Base):
    """Named entity extracted from conversations for the Knowledge Graph."""
    __tablename__ = "kg_entities"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    name = Column(String(255), nullable=False)
    entity_type = Column(String(50), nullable=False)  # person, place, organization, thing, event, concept
    description = Column(Text, nullable=True)
    embedding = Column(
        Vector(EMBEDDING_DIMENSION) if PGVECTOR_AVAILABLE else Text,
        nullable=True
    )
    mention_count = Column(Integer, default=1)
    first_seen_at = Column(DateTime, default=_utcnow)
    last_seen_at = Column(DateTime, default=_utcnow)
    is_active = Column(Boolean, default=True, index=True)
    # FK to atoms registry + denormalized circle_tier for SQL filter perf.
    # Back-fill from old scope='personal'->0(self), yaml-defined->2(household)
    # in pc20260420_circles_v1 migration.
    atom_id = Column(String(36), ForeignKey("atoms.atom_id", ondelete="CASCADE"), nullable=True)
    circle_tier = Column(Integer, nullable=False, default=0)

    # --- Structured Memory (Phase 0): canonicalization + multi-type ---
    # NULL canonical_id == this row IS canonical/live; non-NULL == tombstone
    # pointing at the surviving entity (mirrors procedural_skills.merged_into_id).
    # merge_entities sets the pointer + is_active=False and reparents
    # kg_relations FKs to the winner. Reads filter `canonical_id IS NULL`.
    canonical_id = Column(
        Integer, ForeignKey("kg_entities.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    # Absorbed alternate spellings / aliases, accumulated on the canonical row.
    # JSON on sqlite (test shim), JSONB on Postgres (GIN-indexed in migration).
    surface_forms = Column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False, default=list, server_default=sa_text("'[]'"),
    )
    # Multi-type superset, e.g. ["person","musician"]. The scalar entity_type
    # stays the PRIMARY type for back-compat display/filter; entity_types is the
    # full set. Backfilled to [entity_type] in the Phase-0 migration.
    entity_types = Column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False, default=list, server_default=sa_text("'[]'"),
    )
    # Optional external grounding (e.g. Wikidata QID). Column only — no runtime
    # linker (offline-first); reserved for a later phase.
    external_id = Column(String(64), nullable=True, index=True)

    __table_args__ = (
        Index('ix_kg_entities_user_active', 'user_id', 'is_active'),
        Index('idx_kg_entities_owner_tier', 'user_id', 'circle_tier'),
        # GIN index on surface_forms is created in the Phase-0 migration
        # (postgresql_using='gin' + jsonb_path_ops) — not here, mirroring the
        # vector-index convention (indexes that need a PG opclass live in
        # migrations, not create_all, so the sqlite test shim stays clean).
    )

    user = relationship("User", foreign_keys=[user_id])
    # Self-reference to the surviving (canonical) entity when this row is a
    # merge tombstone. remote_side keeps it a many-to-one toward the winner.
    canonical = relationship(
        "KGEntity", foreign_keys=[canonical_id], remote_side="KGEntity.id",
    )
    subject_relations = relationship(
        "KGRelation", foreign_keys="KGRelation.subject_id",
        back_populates="subject", cascade="all, delete-orphan"
    )
    object_relations = relationship(
        "KGRelation", foreign_keys="KGRelation.object_id",
        back_populates="object", cascade="all, delete-orphan"
    )


class KGRelation(Base):
    """Directed relation between two entities in the Knowledge Graph."""
    __tablename__ = "kg_relations"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    subject_id = Column(Integer, ForeignKey("kg_entities.id"), nullable=False, index=True)
    predicate = Column(String(100), nullable=False)
    object_id = Column(Integer, ForeignKey("kg_entities.id"), nullable=False, index=True)
    confidence = Column(Float, default=0.8)
    source_session_id = Column(String(255), nullable=True)
    # source_session_id names the FIRST source only. True = another one asserted
    # the edge too; NULL = created before this was recorded.
    other_sources = Column(Boolean, nullable=True)
    created_at = Column(DateTime, default=_utcnow)
    is_active = Column(Boolean, default=True, index=True)

    # Circles v1: FK to atoms + denormalized circle_tier.
    # Back-fill from MIN(subject.circle_tier, object.circle_tier) in
    # pc20260420_circles_v1 migration. Cascade rule for runtime tier changes
    # lives in AtomService.update_tier (when a kg_node tier changes, all
    # incident relations recompute their tier in the same transaction).
    atom_id = Column(String(36), ForeignKey("atoms.atom_id", ondelete="CASCADE"), nullable=True)
    circle_tier = Column(Integer, nullable=False, default=0)
    # #1625: tier of the most private document that asserted this edge (NULL = no
    # document source). circle_tier = LEAST(subject, object, tier_cap); it only
    # goes down. The rule lives in services/kg_edge_tier.py.
    tier_cap = Column(Integer, nullable=True)

    # --- Structured Memory (Phase 0): provenance ---
    # Who ASSERTED this fact (the authenticated speaker at extraction time),
    # distinct from user_id (the graph OWNER). Enables "who told me X about Y".
    stated_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    # The specific message the assertion was extracted from (when available).
    source_message_id = Column(Integer, ForeignKey("messages.id", ondelete="SET NULL"), nullable=True)
    # Validity interval (#875 stage 1, docs/design/kg-bitemporal-edges.md §5).
    # NULL valid_from = "holds, start unknown" — deliberately NOT backfilled from
    # created_at: the extraction time is not the time a fact began to hold.
    # NULL valid_to = "still holds". Only one time axis; created_at already is the
    # de-facto transaction axis. Validity is NOT is_active (§4): is_active already
    # carries five unrelated meanings (merge dedup, cascade, cleanup, wikilink
    # removed, manual delete) and must not gain a sixth.
    valid_from = Column(DateTime, nullable=True)
    valid_to = Column(DateTime, nullable=True)
    # Which relation superseded this one — makes every expire explainable and
    # exactly reversible (null both columns). SET NULL keeps the expired edge if
    # its successor is ever hard-deleted.
    invalidated_by_relation_id = Column(
        Integer, ForeignKey("kg_relations.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        Index('idx_kg_relations_subj_tier', 'subject_id', 'circle_tier'),
        Index('idx_kg_relations_obj_tier', 'object_id', 'circle_tier'),
        # Partial: expired edges are never read in normal operation (§5.1).
        Index(
            'idx_kg_relations_live', 'subject_id', 'predicate',
            postgresql_where=sa_text("is_active = true AND valid_to IS NULL"),
        ),
    )

    subject = relationship("KGEntity", foreign_keys=[subject_id], back_populates="subject_relations")
    object = relationship("KGEntity", foreign_keys=[object_id], back_populates="object_relations")
    user = relationship("User", foreign_keys=[user_id])


# KG merge-proposal review queue (Structured Memory Phase 1, T5)
KG_MERGE_PROPOSAL_PENDING = "pending"
KG_MERGE_PROPOSAL_APPROVED = "approved"
KG_MERGE_PROPOSAL_REJECTED = "rejected"
# A concurrent approve already merged one side before this one applied (#3):
# the merge was a no-op, so the proposal is closed as superseded rather than
# flipped to a misleading "approved" (owner sees nothing changed).
KG_MERGE_PROPOSAL_SUPERSEDED = "superseded"
# Why a proposal exists instead of an auto-merge:
KG_MERGE_REASON_CROSS_TIER = "cross_tier"  # endpoints at different tiers — needs owner sign-off (D3)
KG_MERGE_REASON_GRAY_ZONE = "gray_zone"    # probably the same thing, but not for a machine to decide alone: below the auto bar (D10) OR above it without a disambiguating description (#1329)
KG_MERGE_REASON_NAME_TYPO = "name_typo"    # person names that differ by ONE in-token edit — review, never auto-merge (#876 field data)
KG_MERGE_REASON_CROSS_TYPE = "cross_type"  # entity TYPES disjoint (place vs organization) — review, never auto-merge
KG_MERGE_REASON_NAME_IDENTIFIER = "name_identifier"  # names differ only in a digit-bearing token (version, ordinal, year) — review, never auto-merge, never bulk-folded (#1329)

# Reasons whose pair might be two different THINGS. `resolve_cluster` refuses to
# BULK-merge these: the cluster card shows a count, not the two names, and one such
# edge joins components that were never compared.
#
# NOT "everything the reconciler refuses to auto-merge" — that set is far larger
# and bulk-folding it is the point of the cluster view: a `gray_zone` pair carries
# `block_auto_merge` from `_embedding_match_low_signal` (no description to tell
# them apart) and is exactly what the owner decides once. `gray_zone` says
# "probably the same thing, a machine should not decide alone"; `name_typo` says
# "maybe two different PEOPLE, one character apart", `name_identifier` "two
# different releases/accounts/years — the names differ only in a number" (#1329:
# a cluster of "Product A - 1.2.x" would otherwise fold a release series in one
# click). Only the latter kinds belong in here.
#
# The bar reads `reason` because `block_auto_merge` is a find-time flag on
# `MergeCandidate` and never reaches the queue.
KG_MERGE_WEAK_REASONS = frozenset({KG_MERGE_REASON_NAME_TYPO, KG_MERGE_REASON_NAME_IDENTIFIER})


# --- Contact points (#1240) -------------------------------------------------
# A phone/mobile/fax number (later mail, web, postal) is an ATTRIBUTE of a person
# or organization, never a KG node: a shared switchboard or family landline as a
# node would pull strangers together in graph expansion (docs/design/kg-contact-points.md §3).
CONTACT_POINT_KIND_PHONE = "phone"
CONTACT_POINT_KIND_MOBILE = "mobile"
CONTACT_POINT_KIND_FAX = "fax"
CONTACT_POINT_KINDS = (CONTACT_POINT_KIND_PHONE, CONTACT_POINT_KIND_MOBILE, CONTACT_POINT_KIND_FAX)
CONTACT_POINT_PHONE_KINDS = CONTACT_POINT_KINDS  # all v1 kinds normalize to E.164
CONTACT_POINT_LABELS = ("private", "work")
CONTACT_POINT_SOURCE_MANUAL = "manual"
CONTACT_POINT_SOURCE_TYPES = (CONTACT_POINT_SOURCE_MANUAL, "vcard", "chat", "document", "email")


class KGEntityContactPoint(Base):
    """A way to reach a KG entity: one normalized value with provenance (#1240).

    Tier: ``circle_tier = LEAST(entity tier, source_tier)`` -- one rule, one place
    (``services/contact_point_tier.py``). ``source_tier`` is the tier of the source
    the value came from. For an automatic source (document, vCard, chat) it only
    ever goes DOWN (a document made more private lowers it, a more open one does not
    lift it); only a value the owner entered by hand may be opened again. Never an atom of its own: explicit grants
    act on the entity (``contact_points_circles_filter``).

    ``valid_to`` NULL = still valid. A value ends only when a source says so (an
    explicit replacement, a vCard re-import without it, a merge collision, a
    soft-deleted entity) -- a second number alone never ends the first.
    """
    __tablename__ = "kg_entity_contact_points"

    id = Column(Integer, primary_key=True)
    entity_id = Column(Integer, ForeignKey("kg_entities.id", ondelete="CASCADE"), nullable=False, index=True)
    # Same rule as kg_entities.user_id: a user who still holds data is not deleted.
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    kind = Column(String(16), nullable=False)
    label = Column(String(16), nullable=True)
    value = Column(Text, nullable=False)          # verbatim, as in the source
    normalized = Column(Text, nullable=False)     # E.164 for phone kinds
    source_type = Column(String(16), nullable=False, default=CONTACT_POINT_SOURCE_MANUAL)
    source_ref = Column(Text, nullable=True)      # message id, vCard UID, ...
    # Real FK so a re-extracted or deleted document takes its values along (A2).
    document_id = Column(Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=True, index=True)
    confidence = Column(Float, nullable=True)
    source_tier = Column(Integer, nullable=False, default=0, server_default="0")
    circle_tier = Column(Integer, nullable=False, default=0, server_default="0")
    valid_from = Column(DateTime, nullable=True)
    valid_to = Column(DateTime, nullable=True)
    superseded_by_id = Column(
        Integer, ForeignKey("kg_entity_contact_points.id", ondelete="SET NULL"), nullable=True,
    )
    created_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, default=_utcnow, nullable=False, server_default=sa_text("now()"))

    __table_args__ = (
        # One live value per (entity, kind, normalized); ended rows may repeat.
        Index(
            "uq_contact_points_live", "entity_id", "kind", "normalized", unique=True,
            postgresql_where=sa_text("valid_to IS NULL"),
        ),
        # Reverse lookup: "whose number is this?"
        Index("idx_contact_points_normalized", "normalized"),
    )

    entity = relationship("KGEntity", foreign_keys=[entity_id])


class KgMergeProposal(Base):
    """A reconciler-proposed entity merge awaiting owner review (D3).

    The background reconciler auto-merges only same-tier, high-confidence
    duplicates. Cross-tier pairs (which could change who can see the merged
    node) and gray-zone pairs (similar but below the auto threshold) are NOT
    merged silently — they land here for the owner to approve/reject on
    /brain/review. Approval routes through KnowledgeGraphService.merge_entities
    (loser -> winner), which keeps the merge invariants (tier=MIN, never raise
    visibility).
    """
    __tablename__ = "kg_merge_proposals"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    loser_entity_id = Column(Integer, ForeignKey("kg_entities.id", ondelete="CASCADE"), nullable=False)
    winner_entity_id = Column(Integer, ForeignKey("kg_entities.id", ondelete="CASCADE"), nullable=False)
    similarity = Column(Float, nullable=False, default=0.0)
    loser_tier = Column(Integer, nullable=False, default=0)
    winner_tier = Column(Integer, nullable=False, default=0)
    reason = Column(String(30), nullable=False, default=KG_MERGE_REASON_CROSS_TIER)
    status = Column(String(20), nullable=False, default=KG_MERGE_PROPOSAL_PENDING, index=True)
    created_at = Column(DateTime, default=_utcnow)
    resolved_at = Column(DateTime, nullable=True)
    resolved_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    __table_args__ = (
        Index("ix_kg_merge_proposals_user_status", "user_id", "status"),
        # one pending proposal per ordered pair (partial unique) is created in
        # the migration (PG WHERE-predicate index — not expressible portably here).
    )

    loser = relationship("KGEntity", foreign_keys=[loser_entity_id])
    winner = relationship("KGEntity", foreign_keys=[winner_entity_id])


# kg_description_proposals.status. A closed row (anything but pending) never
# carries the proposed text any more.
KG_DESCRIPTION_PROPOSAL_PENDING = "pending"
KG_DESCRIPTION_PROPOSAL_APPROVED = "approved"
KG_DESCRIPTION_PROPOSAL_REJECTED = "rejected"
KG_DESCRIPTION_PROPOSAL_SUPERSEDED = "superseded"
KG_DESCRIPTION_SOURCE_TURN = "turn"
KG_DESCRIPTION_SOURCE_DOCUMENT = "document"


class KgDescriptionProposal(Base):
    """A description / extra types a private source suggested for a shared entity (#1753).

    ``resolve_entity`` does not put content from a source onto an entity that is
    readable more widely than the source (#1747). The candidate lands here
    instead, visible to the OWNER OF THE SOURCE only, who approves (optionally
    edited) or rejects it on /brain/review.

    Deliberately NOT an atom: no ``circle_tier``, no embedding, no ``atom_id``.
    That keeps the row out of ``circle_sql``, the polymorphic store, graph
    expansion, federation and the reconciler by construction. Every source
    reference is a real FK with ON DELETE CASCADE: deleting the conversation or
    the document deletes the text drawn from it.
    """
    __tablename__ = "kg_description_proposals"

    id = Column(Integer, primary_key=True)
    # Owner of the SOURCE (not of the entity, which may be ownerless).
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    entity_id = Column(Integer, ForeignKey("kg_entities.id", ondelete="CASCADE"), nullable=False)
    status = Column(String(20), nullable=False, default=KG_DESCRIPTION_PROPOSAL_PENDING,
                    server_default=KG_DESCRIPTION_PROPOSAL_PENDING)
    # NULL on every closing transition.
    proposed_description = Column(Text, nullable=True)
    # Only types the entity did not carry at capture time.
    proposed_types = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=False,
                            default=list, server_default="[]")
    source_kind = Column(String(16), nullable=False)
    document_id = Column(Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id", ondelete="CASCADE"), nullable=True)
    # Keyed digests of what the owner rejected for this entity (never the text).
    rejected_digests = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=False,
                              default=list, server_default="[]")
    source_tier = Column(Integer, nullable=False, default=0, server_default="0")
    entity_tier_at_capture = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, nullable=False, default=_utcnow, server_default=sa_text("now()"))
    updated_at = Column(DateTime, nullable=False, default=_utcnow, server_default=sa_text("now()"))
    resolved_at = Column(DateTime, nullable=True)
    resolved_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        Index("ix_kg_description_proposals_user_status", "user_id", "status"),
        # The FK columns are indexed: each is the lookup side of an ON DELETE CASCADE.
        Index("ix_kg_description_proposals_entity_id", "entity_id"),
        Index("ix_kg_description_proposals_document_id", "document_id"),
        Index("ix_kg_description_proposals_conversation_id", "conversation_id"),
        # One open proposal per (source owner, entity).
        Index(
            "uq_kg_description_proposals_pending", "user_id", "entity_id",
            unique=True, postgresql_where=sa_text("status = 'pending'"),
        ),
    )


class PdfSplitProposal(Base):
    """A detector-proposed multi-document PDF split awaiting owner review.

    The ingest-time detector auto-splits only when EVERY proposed piece clears
    the confidence threshold (whole-file gate). Anything uncertain lands here
    for the owner to approve (optionally with edited page ranges) or reject
    (treat as a single document) on /brain/review. Approval routes through
    services/pdf_splitter.execute_split, the same path the worker's auto-split
    uses. The parent document sits in status='split_review' while pending.
    """
    __tablename__ = "pdf_split_proposals"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    document_id = Column(
        Integer,
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # NOTE: no standalone user_id index — the composite (user_id, status)
    # below covers user_id-leading lookups; keeping the column un-indexed
    # matches the PG migration exactly (no fresh-vs-migrated schema drift).
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    status = Column(
        String(20), nullable=False, default=PDF_SPLIT_PROPOSAL_PENDING, index=True
    )
    # Proposed pieces: [{start_page, end_page, title, doc_type, confidence}].
    proposal = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=False)
    # Per-page evidence shown in the review UI:
    # [{page, snippet, quality_ok, via_vlm}].
    page_signals = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    page_count = Column(Integer, nullable=False)
    overall_confidence = Column(Float, nullable=False, default=0.0)
    created_at = Column(DateTime, default=_utcnow)
    resolved_at = Column(DateTime, nullable=True)
    resolved_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    __table_args__ = (
        Index("ix_pdf_split_proposals_user_status", "user_id", "status"),
        # One PENDING proposal per document. Declared here (with per-dialect
        # WHERE predicates) so create_all-built schemas — the sqlite test
        # harness AND fresh installs, which skip the migration's table DDL —
        # enforce the same invariant as migrated PG databases.
        Index(
            "uq_pdf_split_proposals_pending_doc",
            "document_id",
            unique=True,
            postgresql_where=sa_text("status = 'pending'"),
            sqlite_where=sa_text("status = 'pending'"),
        ),
    )

    document = relationship("Document", foreign_keys=[document_id])


class SimbaIngestProposal(Base):
    """A watch-folder-ingested PDF awaiting owner confirmation before the
    (irreversible) upload to the Simba tax portal.

    Created by the document-worker's post-ingest hook (xidra only, PDF only,
    source='folder_ingest') with a content-classified category/type SUGGESTION.
    The owner confirms it on /brain/review — optionally editing category/type —
    which triggers the real upload, or rejects it. Nothing is ever auto-uploaded
    to the tax accountant.
    """
    __tablename__ = "simba_ingest_proposals"

    id = Column(Integer, primary_key=True, index=True)
    document_id = Column(
        Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    status = Column(String(20), nullable=False, default=SIMBA_PROPOSAL_PENDING, index=True)
    filename = Column(String, nullable=False)
    # Content-derived suggestion (nullable — the user picks/edits on review).
    suggested_category = Column(String(100), nullable=True)
    suggested_type = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=_utcnow)
    resolved_at = Column(DateTime, nullable=True)
    # Set by the claim: when and under which Bezeichnung it was sent, so an upload
    # without an answer can be found in the portal.
    upload_started_at = Column(DateTime, nullable=True)
    upload_description = Column(String(100), nullable=True)
    resolved_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    __table_args__ = (
        Index("ix_simba_ingest_proposals_user_status", "user_id", "status"),
        # One open proposal per document (create_all + migrated PG parity): while an
        # upload is on its way, a second proposal would be a second upload.
        Index(
            "uq_simba_ingest_proposals_open_doc",
            "document_id",
            unique=True,
            postgresql_where=sa_text("status IN ('pending', 'uploading')"),
            sqlite_where=sa_text("status IN ('pending', 'uploading')"),
        ),
    )

    document = relationship("Document", foreign_keys=[document_id])


# KB near-duplicate DOCUMENT proposal review queue (#1170).
DOC_DUP_PROPOSAL_PENDING = "pending"
DOC_DUP_PROPOSAL_APPROVED = "approved"
DOC_DUP_PROPOSAL_REJECTED = "rejected"
# A concurrent approve already resolved one of the two documents (superseded or
# deleted) before this one applied — the pair is moot, closed as superseded.
DOC_DUP_PROPOSAL_SUPERSEDED = "superseded"

# Which signal flagged the pair (kept for the review UI + telemetry):
DOC_DUP_SIGNAL_SHARED_IDENTIFIER = "shared_identifier"  # same category='identifier' normalized_value (P1)
DOC_DUP_SIGNAL_TEXT_SIMILARITY = "text_similarity"      # near-identical normalized text (P3)
DOC_DUP_SIGNAL_METADATA_IDENTITY = "metadata_identity"  # same issuer+date+total+page_count (P3)

# How the owner chose to resolve an approved pair (set at approve time):
DOC_DUP_RESOLUTION_SUPERSEDE = "supersede"  # recoverable — loser marked superseded_by, kept
DOC_DUP_RESOLUTION_DELETE = "delete"        # loser deleted via the standard document-delete path


class DocumentDuplicateProposal(Base):
    """A detector-proposed near-duplicate KB document pair awaiting owner review.

    The KB near-duplicate detector (services/document_dedupe_service.py) finds
    two DOCUMENTS that byte-hash dedup can't (different file_hash) yet are
    duplicates by content evidence — primarily a shared document-unique
    identifier fact (same invoice/order number, category='identifier'
    normalized_value). Nothing is ever auto-deleted: each candidate lands here
    for the owner to approve (choosing supersede vs delete per-pair, #1170) or
    reject on /brain/review — the same propose-only safety model as the KG
    merge-proposal / PDF-split / Simba-ingest queues.

    The pair is stored ORDERED (document_a_id < document_b_id) so the partial
    unique index keeps at most one PENDING proposal per unordered pair — the
    detector relies on this to stay idempotent across runs.
    """
    __tablename__ = "document_duplicate_proposals"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    document_a_id = Column(
        Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    document_b_id = Column(
        Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    signal = Column(String(30), nullable=False, default=DOC_DUP_SIGNAL_SHARED_IDENTIFIER)
    # The evidence: for shared_identifier, "<kind>=<normalized_value>".
    shared_key = Column(Text, nullable=True)
    similarity = Column(Float, nullable=False, default=1.0)
    # Detector's survivor suggestion (Paperless-linked > most facts > lowest id);
    # the owner can override at approve time.
    suggested_survivor_id = Column(
        Integer, ForeignKey("documents.id", ondelete="SET NULL"), nullable=True
    )
    status = Column(String(20), nullable=False, default=DOC_DUP_PROPOSAL_PENDING, index=True)
    # Set at approve: 'supersede' or 'delete' (owner's per-pair choice).
    resolution = Column(String(16), nullable=True)
    created_at = Column(DateTime, default=_utcnow)
    resolved_at = Column(DateTime, nullable=True)
    resolved_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    __table_args__ = (
        Index("ix_document_duplicate_proposals_user_status", "user_id", "status"),
        # One PENDING proposal per ordered (a, b) pair (create_all + migrated PG
        # parity); the detector stores a<b so this covers the unordered pair.
        Index(
            "uq_document_duplicate_proposals_pending_pair",
            "document_a_id",
            "document_b_id",
            unique=True,
            postgresql_where=sa_text("status = 'pending'"),
            sqlite_where=sa_text("status = 'pending'"),
        ),
    )

    document_a = relationship("Document", foreign_keys=[document_a_id])
    document_b = relationship("Document", foreign_keys=[document_b_id])


class MemoryHistory(Base):
    """Audit trail for memory modifications (create/update/delete)."""
    __tablename__ = "memory_history"

    id = Column(Integer, primary_key=True, index=True)
    memory_id = Column(Integer, ForeignKey("conversation_memories.id"), nullable=False, index=True)
    action = Column(String(20), nullable=False, index=True)
    old_content = Column(Text, nullable=True)
    old_category = Column(String(20), nullable=True)
    old_importance = Column(Float, nullable=True)
    new_content = Column(Text, nullable=True)
    new_category = Column(String(20), nullable=True)
    new_importance = Column(Float, nullable=True)
    changed_by = Column(String(30), nullable=False, default=MEMORY_CHANGED_BY_SYSTEM)
    created_at = Column(DateTime, default=_utcnow)

    memory = relationship("ConversationMemory", foreign_keys=[memory_id])


# Memory v2 Shadow Log — Lane B/2 phase-A comparison substrate.
#
# Records every turn the dispatcher routes through v2-shadow mode.
# Stores both v1's outcome (what the user actually saw — committed) and
# v2's outcome (what would have happened — rolled back via savepoint).
# Enables a daily diff report measuring v1-vs-v2 parity before flipping
# memory_extraction_v2_authoritative=True.
#
# Operational rule (per the locked plan's "Forgetting (new) — DROPPED"
# decision and the v2 shadow protocol): this table grows monotonically;
# no auto-cleanup. Operators can prune via a one-shot SQL after the
# Phase B flip lands.

class MemoryV2ShadowLog(Base):
    """Per-turn v1/v2 outcome record for Phase A shadow-mode validation."""
    __tablename__ = "memory_v2_shadow_log"

    id = Column(Integer, primary_key=True, index=True)
    created_at = Column(DateTime, default=_utcnow, nullable=False, index=True)
    # ON DELETE SET NULL must mirror the alembic migration. Without
    # ondelete= here, create_all() (used by CI test fixtures) emits a
    # RESTRICT FK that diverges from the production migration and
    # fails user-deletion with IntegrityError.
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    session_id = Column(String(255), nullable=True, index=True)
    lang = Column(String(10), nullable=True)

    # v1: what actually shipped to the user (authoritative).
    v1_outcome = Column(String(20), nullable=True)  # e.g. "saved_3" or "noop_should_extract_false"
    v1_extracted_count = Column(Integer, nullable=True)
    v1_latency_seconds = Column(Float, nullable=True)

    # v2: what would have happened (rolled back via savepoint).
    v2_outcome = Column(String(20), nullable=True)  # "noop" | "add" | "update" | "delete" | "fallback" | "error"
    v2_ops_json = Column(Text, nullable=True)       # full MemoryOpsList serialization
    v2_extracted_count = Column(Integer, nullable=True)
    v2_fallback_reason = Column(String(40), nullable=True)  # parse_error|llm_timeout|id_reject|schema_reject|null
    v2_latency_seconds = Column(Float, nullable=True)
    v2_error = Column(String(80), nullable=True)  # type(exc).__name__ when shadow swallowed an exception

    user = relationship("User", foreign_keys=[user_id])


# ==========================================================================
# BLE Presence Detection (moved to ha_glue/models/database.py — re-exported below)
# ==========================================================================


# System Setting Keys
SETTING_WAKEWORD_KEYWORD = "wakeword.keyword"
SETTING_WAKEWORD_THRESHOLD = "wakeword.threshold"
SETTING_WAKEWORD_COOLDOWN_MS = "wakeword.cooldown_ms"
SETTING_NOTIFICATION_WEBHOOK_TOKEN = "notification.webhook_token"
# Revocable Bearer token the renfield-mcp-filesystem server presents on the
# folder-ingest push (POST /api/folder-ingest/document). Minted by the admin
# token route (T14), verified constant-time on every push.
SETTING_FOLDER_INGEST_TOKEN = "folder_ingest.token"
# Revocable Bearer token the renfield-mcp-email-ingest server presents on the
# email-ingest push (POST /api/email-ingest/document). Separate from the
# folder-ingest token so the two watchers are independently revocable.
SETTING_EMAIL_INGEST_TOKEN = "email_ingest.token"

SYSTEM_SETTING_KEYS = [
    SETTING_WAKEWORD_KEYWORD,
    SETTING_WAKEWORD_THRESHOLD,
    SETTING_WAKEWORD_COOLDOWN_MS,
    SETTING_NOTIFICATION_WEBHOOK_TOKEN,
    SETTING_FOLDER_INGEST_TOKEN,
    SETTING_EMAIL_INGEST_TOKEN,
]


# ==========================================================================
# Paperless Document Audit (moved to ha_glue/models/database.py)
# Radio Favorites (moved to ha_glue/models/database.py)
# ==========================================================================


# ==========================================================================
# Circles v1 — concentric privacy access model
# ==========================================================================
#
# Schema overview (per design doc and pc20260420_circles_v1_schema.py):
#
#   Circle              per-user dimension config + default capture policy
#   CircleMembership    (owner, member, dimension, value) — F-Generalize
#   Atom                polymorphic registry: one row per piece of info
#                       (chunk / kg_node / kg_edge / conversation_memory)
#                       with a circle policy (JSON) and FK to source row
#   AtomExplicitGrant   per-resource exception grant (subsumes legacy
#                       KBPermission; applied alongside circle tier via
#                       MAX-permissive semantics)
#
# The five tier indices map to DESIGN.md tier visual language:
#   0 = self        (deepest crimson  #a5162f)
#   1 = trusted     (brand crimson    #e63e54)
#   2 = household   (cream            #f0e6d3)
#   3 = extended    (light turquoise  #71fbd0)
#   4 = public      (deep turquoise   #00937c)

# Tier integer constants — keep in sync with the alembic migration and
# CircleResolver. Public surface for callers that need to reference tiers
# without hard-coding integers.
TIER_SELF = 0
TIER_TRUSTED = 1
TIER_HOUSEHOLD = 2
TIER_EXTENDED = 3
TIER_PUBLIC = 4

# The lowest tier a federation pairing may grant. Tier 0 ("self") is owner-only:
# granting it to another instance would open everything the owner keeps for
# themselves. Enforced in the pairing routes, the pairing service, the
# ``peer_users`` CHECK constraint and ``circle_sql.PeerScope``.
MIN_PEER_GRANTED_TIER = TIER_TRUSTED

# Atom type discriminators — one per source table the polymorphic registry
# wraps. Keep in sync with PolymorphicAtomStore source dispatch.
# 'kb_chunk' was retired in pc20260423_atoms_per_document; historical alembic
# migrations hard-code that string literal where they still need it.
ATOM_TYPE_KB_DOCUMENT = "kb_document"
ATOM_TYPE_KG_NODE = "kg_node"
ATOM_TYPE_KG_EDGE = "kg_edge"
ATOM_TYPE_CONVERSATION_MEMORY = "conversation_memory"
ATOM_TYPE_PROCEDURAL_SKILL = "procedural_skill"
ATOM_TYPE_DOCUMENT_FACT = "document_fact"
ATOM_TYPE_NOTE = "note"
# A conversation and a meeting are SHARED artifacts (auth-on cutover §8.1): both
# carry a tier and reach their members through circle_sql, not owner equality.
ATOM_TYPE_CONVERSATION = "conversation"
ATOM_TYPE_MEETING = "meeting"

# DocumentFact.category discriminators (Schicht A). 'identifier' = a deterministic
# regex hit (Steuernummer, IBAN, Rechnungsnummer); 'obligation' = an LLM-extracted
# actionable (zahlung/kuendigung/widerspruch/...) carrying a date/amount + legal_gate;
# 'universal' = a query-layer fact (issuer, total). Free text; no CHECK constraint.
DOC_FACT_CATEGORY_IDENTIFIER = "identifier"
DOC_FACT_CATEGORY_OBLIGATION = "obligation"
DOC_FACT_CATEGORY_UNIVERSAL = "universal"
# DocumentFact.source — provenance/trust: deterministic regex vs LLM inference.
DOC_FACT_SOURCE_DETERMINISTIC = "deterministic"
DOC_FACT_SOURCE_LLM = "llm"

# ObligationAcknowledgement.milestone — the lead-time bucket the notifier fired,
# OR the reserved sentinel "confirmed" written by the agenda's Bestätigen action.
# A "confirmed" ack for (fact, owner) suppresses all further notifier milestones
# for that obligation (the user has handled it). Free text; values are produced
# only by services/obligation_deadline_notifier.current_milestone + the confirm
# route, never by the LLM, so no CHECK constraint.
OBLIGATION_MILESTONE_CONFIRMED = "confirmed"

# ProceduralSkill.source discriminators are declared up-file (in front of
# the ORM class body that references them as Column defaults). Asserting
# the canonical values here so a future drift between the two declaration
# sites fails at import time instead of silently desyncing.
assert SKILL_SOURCE_AUTO_EXTRACTED == "auto_extracted"
assert SKILL_SOURCE_SEED == "seed"
assert SKILL_SOURCE_USER_CREATED == "user_created"

# Atom explicit grant permission levels — mirrors the legacy KB_PERM_*
# values for migration parity.
ATOM_GRANT_READ = "read"
ATOM_GRANT_WRITE = "write"
ATOM_GRANT_ADMIN = "admin"


class Circle(Base):
    """
    Per-user circle configuration: dimension definitions + default capture policy.

    One row per user that has circles enabled. The dimension_config is a JSON
    blob that defines the access dimensions for this user's circles (e.g.,
    {"tier": {"shape": "ladder", "values": [...]}}). For households, only
    the 'tier' dimension is configured; for enterprise deployments (per Reva),
    additional 'tenant' or 'project' dimensions can be added.

    The default_capture_policy says what circle membership new atoms are
    captured at by default for THIS user — privacy-positive default is
    {"tier": 0} (self).
    """
    __tablename__ = "circles"

    owner_user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    dimension_config = Column(JSON, nullable=False)
    default_capture_policy = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    owner = relationship("User", foreign_keys=[owner_user_id])


class CircleMembership(Base):
    """
    Per-user-per-dimension membership entry in another user's circles.

    Generalized for F-Generalize: dimension is 'tier' for ladder access (depth-
    based: self/trusted/household/extended/public) or 'tenant'/'project' for
    orthogonal-set access (multi-tenant SaaS, matrix orgs).

    Composite PK on (circle_owner, member, dimension) lets a member be in
    multiple dimensions of the same owner's circles simultaneously
    (e.g., dimension='tier' value=2 AND dimension='project' value='falcon').
    """
    __tablename__ = "circle_memberships"

    circle_owner_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    member_user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    dimension = Column(String(32), primary_key=True)  # 'tier' | 'tenant' | 'project'
    value = Column(JSON, nullable=False)  # int for ladder, str for set
    granted_by = Column(Integer, ForeignKey("users.id"), nullable=False)
    granted_at = Column(DateTime, default=_utcnow)

    __table_args__ = (
        Index("idx_memberships_member", "member_user_id", "circle_owner_id"),
    )

    owner = relationship("User", foreign_keys=[circle_owner_id])
    member = relationship("User", foreign_keys=[member_user_id])
    granter = relationship("User", foreign_keys=[granted_by])


class Atom(Base):
    """
    Polymorphic registry: one row per piece of information that wears a circle.

    Acts as the unified identity layer over heterogeneous source tables
    (document_chunks, kg_entities, kg_relations, conversation_memories).
    Source rows carry a denormalized circle_tier for SQL filter performance,
    but `atoms.policy` is the canonical access policy.

    UUID atom_id is stored as String(36) for portable cross-dialect storage
    (sqlite test harness + postgres production).

    Source-row writers MUST go through AtomService.upsert_atom — direct
    INSERTs to source tables are forbidden by code review and a CI lint.
    """
    __tablename__ = "atoms"

    atom_id = Column(String(36), primary_key=True)
    atom_type = Column(String(32), nullable=False, index=True)
    source_table = Column(String(64), nullable=False)
    source_id = Column(String(64), nullable=False)
    owner_user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    policy = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        UniqueConstraint("atom_type", "source_table", "source_id", name="uq_atoms_source"),
        Index("idx_atoms_owner", "owner_user_id"),
    )

    owner = relationship("User", foreign_keys=[owner_user_id])
    explicit_grants = relationship(
        "AtomExplicitGrant",
        back_populates="atom",
        cascade="all, delete-orphan",
    )


class AtomExplicitGrant(Base):
    """
    Per-resource exception grant — subsumes the legacy KBPermission table.

    Applied alongside circle-tier access via MAX-permissive semantics
    (see CircleResolver.can_access_atom): an asker has access to an atom if
    EITHER an explicit grant exists for them OR their tier reaches the atom's
    circle_tier. Solves the "share THIS one document with THIS one person
    without changing their tier" use case (the Notion/Drive/Dropbox pattern).
    """
    __tablename__ = "atom_explicit_grants"

    atom_id = Column(String(36), ForeignKey("atoms.atom_id", ondelete="CASCADE"), primary_key=True)
    granted_to_user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    permission_level = Column(String(16), nullable=False, default=ATOM_GRANT_READ)
    granted_by = Column(Integer, ForeignKey("users.id"), nullable=False)
    granted_at = Column(DateTime, default=_utcnow)
    # Who wrote the grant. NULL = a share-derived grant (legacy KB-share
    # materialisation), which a document move and a share revoke remove.
    # ``ATOM_GRANT_ORIGIN_ADDRESSEE`` = a co-addressee of the document (#1850):
    # it belongs to the document, not to its KB, so move and revoke keep it.
    origin = Column(String(32), nullable=True)

    __table_args__ = (
        Index("idx_grants_grantee", "granted_to_user_id"),
    )

    atom = relationship("Atom", back_populates="explicit_grants")
    grantee = relationship("User", foreign_keys=[granted_to_user_id])
    granter = relationship("User", foreign_keys=[granted_by])


# atom_explicit_grants.origin of a grant the addressee rule wrote (#1850).
ATOM_GRANT_ORIGIN_ADDRESSEE = "addressee"


class AtomPermissionGrant(Base):
    """A grant to every user whose role holds ``permission`` (#1850).

    Evaluated at QUERY time (``circle_sql``: the asker's CURRENT role must hold
    the permission), so it follows the role: a user who gains the permission
    reaches the atom at once, a user who loses it loses the atom with the same
    statement. Nothing is synchronised on a role change, so nothing can be
    forgotten. Used for ``kb_document`` atoms only (the document filters; the
    facts follow their document): the addressee rule grants every ``admin``.
    """
    __tablename__ = "atom_permission_grants"

    atom_id = Column(String(36), ForeignKey("atoms.atom_id", ondelete="CASCADE"), primary_key=True)
    permission = Column(String(64), primary_key=True)
    granted_at = Column(DateTime, default=_utcnow)


#: Review states of an addressee review (#1850).
ADDRESSEE_REVIEW_PENDING = "pending"
ADDRESSEE_REVIEW_RESOLVED = "resolved"
#: Why an addressee review exists: one recipient line names more than one
#: person, or a name/alias is claimed by more than one person.
ADDRESSEE_REVIEW_REASON_RECIPIENT = "recipient_names_several"
ADDRESSEE_REVIEW_REASON_ALIAS = "alias_claimed_by_several"


class DocumentAddresseeReview(Base):
    """An auto-ingested document whose addressee is ambiguous (#1850).

    The addressee rule files the document under the admin account and opens
    ONE row per document here; an admin resolves it on ``/brain/review`` by
    picking the person, which re-homes the document through the same rule
    (``services/document_addressee.resolve_review``). A resolved row is the
    rule's memory: a re-run gives the document to ``resolved_user_id`` instead
    of calling it ambiguous again. Ids and a reason code only -- no name, no
    title is stored or logged.
    """
    __tablename__ = "document_addressee_reviews"

    id = Column(Integer, primary_key=True)
    document_id = Column(
        Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, unique=True,
    )
    reason = Column(String(32), nullable=False)
    #: The people the ambiguous recipient names (ids, document order).
    candidate_user_ids = Column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=False, default=list, server_default="[]",
    )
    status = Column(String(16), nullable=False, default=ADDRESSEE_REVIEW_PENDING,
                    server_default=ADDRESSEE_REVIEW_PENDING)
    resolved_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    resolved_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, default=_utcnow, nullable=False, server_default=sa_text("now()"))
    resolved_at = Column(DateTime, nullable=True)


class DocumentFact(Base):
    """One structured fact extracted from a Document's ``field_text`` (Schicht A).

    Polymorphic atom source (``atom_type='document_fact'``): every row is wrapped
    by an :class:`Atom` so the fact inherits the parent Document's ``circle_tier``
    and participates in cross-source retrieval. Writers go through
    ``SchichtAExtractor`` → ``AtomService.create_with_source`` /
    ``finalize_source_id`` (never a direct INSERT — same rule as other atom sources).

    One table holds three shapes, discriminated by ``category``:
      * ``identifier`` — a deterministic regex hit. ``value`` is the verbatim span,
        ``normalized_value`` the whitespace-collapsed form (poppler ``-layout``
        letter-spaces wide-tracked lines, so the Steuernummer arrives as
        ``11 4 / 5 8 7 6 / 5 2 9 3``; exact lookups MUST use ``normalized_value``).
      * ``obligation`` — an LLM-extracted actionable; carries ``obligation_date``
        (ISO, AS PRINTED — never computed), optional ``amount_*``, ``legal_gate``
        (statutory/widerspruch kinds → always human-confirmed), ``payment_method``.
      * ``universal`` — a query-layer fact (issuer, total).

    ``excerpt`` is the verbatim source span (trust anchor) for every category.
    ``source`` records provenance: ``deterministic`` (regex) vs ``llm`` (inference).
    """
    __tablename__ = "document_facts"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    document_id = Column(Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    category = Column(String(16), nullable=False)   # identifier | obligation | universal
    kind = Column(String(32), nullable=False)       # steuernummer | zahlung | issuer | ...
    value = Column(Text, nullable=False)            # verbatim extracted value/summary
    normalized_value = Column(Text, nullable=True)  # whitespace-collapsed (identifiers)
    excerpt = Column(Text, nullable=True)           # verbatim source span (trust anchor)
    obligation_date = Column(Date, nullable=True)   # deadline/due date AS PRINTED
    amount_value = Column(Numeric(14, 2), nullable=True)
    amount_currency = Column(String(8), nullable=True)
    legal_gate = Column(Boolean, nullable=False, default=False)
    payment_method = Column(String(16), nullable=True)  # manual | lastschrift | ...
    confidence = Column(Float, nullable=True)
    source = Column(String(16), nullable=False, default=DOC_FACT_SOURCE_DETERMINISTIC)
    atom_id = Column(String(36), ForeignKey("atoms.atom_id", ondelete="CASCADE"), nullable=False, index=True)
    circle_tier = Column(Integer, nullable=False, default=0)
    # When True, this fact's circle_tier was set independently (e.g. a public
    # issuer on an otherwise-private document) and the parent-document tier
    # cascade (AtomService.update_tier) MUST NOT overwrite it — sticky in both
    # directions for the life of this fact row, until explicitly reset to the
    # document tier (reset_fact_tier). Re-ingest / re-OCR recreates the fact set
    # from scratch, but the Schicht A ingest hook CARRIES OVERRIDES FORWARD: it
    # snapshots the prior overridden facts by content identity
    # (schicht_a_extractor._fact_identity_key = category + kind + normalized/
    # value signature) and re-applies tier_overridden + the override tier to a
    # matching re-extracted fact. A fact whose content drifted enough not to
    # match reverts to the document tier (fail-safe: never more visible than the
    # parent doc by default).
    tier_overridden = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=_utcnow)

    # Full-text search vector. Post-<id>_document_facts_fts this is a Postgres
    # GENERATED STORED column that unions to_tsvector across all FTS_LANGUAGES
    # over `value || normalized_value || excerpt || kind` — the lookup surface
    # for DocumentFactRetrieval.search(). READ-ONLY from the app: Postgres
    # rejects any INSERT/UPDATE that supplies a value. The FetchedValue()
    # marker keeps the column out of ORM INSERTs/UPDATEs (same pattern as
    # DocumentChunk / ConversationMemory). Sqlite test runs get a plain
    # nullable column; the GENERATED DDL lives only in the migration.
    search_vector = Column(TSVECTOR, FetchedValue(), nullable=True)

    __table_args__ = (
        Index("idx_document_facts_doc_category", "document_id", "category"),
        Index("idx_document_facts_doc_tier", "document_id", "circle_tier"),
    )

    document = relationship("Document", foreign_keys=[document_id])


class Note(Base):
    """A hand-authored atomic note (Phase 4B — Notes as a 5th atom_type).

    First-class atom (``atom_type='note'``): every row is wrapped by an
    :class:`Atom` so the note is circle-tiered, participates in the polymorphic
    RRF store, and surfaces on ``/brain`` / a ``/wissen`` lens. Writers go through
    ``NoteService`` → ``AtomService.create_with_source`` / ``finalize_source_id``
    (never a direct INSERT — the same rule as every atom source; ``atom_id`` is
    NOT NULL). Directly owned + tiered (no KB indirection).

    ``title`` is the ``[[link]]`` key (unique per owner, case-insensitive). The
    note's body is markdown; ``[[Target]]`` links are materialized on the KG
    substrate (a ``kg_entities`` mirror per note + ``kg_relations`` predicate
    ``note_link``) in Phase 4B.2 — see ``docs/design/notes-atom.md``.

    **Retrieval is hybrid** (dense-embedding slice): a dense ``embedding`` (halfvec
    HNSW, queried via a halfvec cast) RRF-fused with the lexical ``search_vector``
    FTS over title+body — mirrors the memory/RAG dense pattern. 4B.1 shipped
    FTS-only; the embedding column + index were added in the dense slice
    (``pc20260721``). Gated by ``notes_semantic_search_enabled``.
    """
    __tablename__ = "notes"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    owner_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    # Optional Project scope (Phase 4A synergy): a scoped note joins the
    # /projects/{id} timeline as a 5th source.
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    title = Column(String(255), nullable=False)
    body = Column(Text, nullable=False, default="", server_default="")
    # Dense semantic retrieval (Phase 4B — dense-embedding slice). Written by
    # NoteService from title+body via get_embed_client() (best-effort — NULL when
    # the embed model is unreachable, and FTS still covers the note). Queried by
    # NoteRetrieval's dense branch via a halfvec cast (halfvec HNSW index in the
    # migration — the document_chunks pattern for >2000-dim embeddings).
    embedding = Column(
        Vector(EMBEDDING_DIMENSION) if PGVECTOR_AVAILABLE else Text,
        nullable=True,
    )
    # FTS over title+body — a GENERATED tsvector column created in the migration
    # (SQLAlchemy never writes it; FetchedValue marks it read-only, mirrors
    # DocumentChunk.search_vector / messages.search_vector).
    search_vector = Column(TSVECTOR, FetchedValue(), nullable=True)
    atom_id = Column(String(36), ForeignKey("atoms.atom_id", ondelete="CASCADE"), nullable=False, index=True)
    circle_tier = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)


class ObligationAcknowledgement(Base):
    """Notified-ledger + Bestätigt state for Schicht A obligation deadlines.

    One table, two row shapes discriminated by ``milestone``:

      * **notifier ledger** — ``milestone`` ∈ {``14d``,``7d``,``3d``,``1d``,
        ``due``,``overdue``}, ``user_id`` = the obligation's OWNER. Written by
        ``services/obligation_deadline_notifier`` after it enqueues a reminder so
        the daily scan never re-fires the same lead-time bucket (idempotent across
        pod restarts — the missed-deadline safety property).
      * **user confirmation** — ``milestone`` = ``"confirmed"`` (the
        ``OBLIGATION_MILESTONE_CONFIRMED`` sentinel), ``user_id`` = whoever
        clicked Bestätigen in the agenda. This is the server home for the
        agenda's former localStorage state. Per-user: a circle peer can confirm
        their OWN view without affecting anyone else's. The notifier only honors
        the OWNER's own confirmed ack (it scans by owner + loads that owner's
        acks) — a peer's confirm hides the row for the peer but does NOT stop the
        owner's reminders, which is the intended owner-targeted behavior.

    Keyed on the stable ``DocumentFact.id`` int PK. ``ON DELETE CASCADE`` from
    both parents so a purged fact / deleted user takes its acks with it.
    """
    __tablename__ = "obligation_acknowledgements"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    document_fact_id = Column(Integer, ForeignKey("document_facts.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    milestone = Column(String(16), nullable=False)  # 14d|7d|3d|1d|due|overdue|confirmed
    created_at = Column(DateTime, default=_utcnow)

    __table_args__ = (
        # One row per (fact, user, milestone) — the notifier's INSERT-or-skip
        # dedup and the confirm route's idempotency both rely on this.
        UniqueConstraint("document_fact_id", "user_id", "milestone", name="uq_obligation_ack_fact_user_milestone"),
        # Hot path: "which of these facts has user U confirmed / been notified about".
        Index("idx_obligation_ack_user_fact", "user_id", "document_fact_id"),
    )


class ObligationPluginReminder(Base):
    """Notified-ledger for obligations a PLUGIN contributes (#1748).

    A plugin obligation has no ``document_facts`` row, so it cannot use
    ``obligation_acknowledgements`` (keyed on the fact id, NOT NULL, FK). Its
    identity is ``(source, item_key)`` as the plugin states it; the deadline
    notifier writes one row per ``(user, source, item_key, milestone)`` so a
    lead-time bucket fires once, restart-safe.

    There is no ``confirmed`` row shape here: a plugin obligation ends when
    the plugin stops returning it, and the notifier then removes its rows
    (only for a source whose handler answered completely) — the core keeps no
    record of an obligation that no longer exists.
    """
    __tablename__ = "obligation_plugin_reminders"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    source = Column(String(32), nullable=False)
    item_key = Column(String(128), nullable=False)
    milestone = Column(String(16), nullable=False)  # 14d|7d|3d|1d|due|overdue
    created_at = Column(DateTime, default=_utcnow)

    __table_args__ = (
        # Leads with user_id: the idempotency key AND the per-user read of the
        # notifier AND the index the users-FK cascade needs.
        UniqueConstraint(
            "user_id", "source", "item_key", "milestone",
            name="uq_obligation_plugin_reminder",
        ),
    )


class ObligationDigestLog(Base):
    """Per-(user, ISO-week) sent-marker for the weekly obligation digest.

    The weekly digest is the safety FLOOR under the per-milestone notifier: one
    owner-targeted summary of every OPEN obligation (no lower date bound), so a
    late-extracted / very-overdue deadline the notifier's grace window missed
    still surfaces. This table dedups it: one row per ``(user_id, period_key)``
    (period_key = ISO ``YYYY-Www``) so a pod restart mid-week never re-sends.

    A dedicated table rather than reusing the ``notifications`` row — those carry
    a ~24h TTL and are reaped by the cleanup scheduler, which would let a
    mid-week restart re-send. The digest marker must outlive the notification.
    """
    __tablename__ = "obligation_digest_log"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    period_key = Column(String(16), nullable=False)  # ISO year-week, e.g. "2026-W23"
    created_at = Column(DateTime, default=_utcnow)

    __table_args__ = (
        UniqueConstraint("user_id", "period_key", name="uq_obligation_digest_user_period"),
    )


class ObligationCalendarPref(Base):
    """Per-user opt-in: which calendar to mirror this user's obligations into.

    The obligation→calendar reconciler only runs for users who have a row here
    (no pref = no sync). ``calendar_name`` is a calendar key from the Calendar
    MCP's ``list_calendars`` (validated writable for the user at set time).
    """
    __tablename__ = "obligation_calendar_pref"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    calendar_name = Column(String(64), nullable=False)
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)


class ObligationCalendarEvent(Base):
    """Sync ledger mapping an obligation fact → its calendar event.

    The reconciler (``services/obligation_calendar_sync``) keeps the user's
    chosen calendar in step with their open obligations: create on first sight,
    update when the date/summary changes, delete when the obligation is handled
    (confirmed), drops out of the window, or its fact is purged. We must keep the
    ``event_id`` to delete/update later, so the FK to ``document_facts`` is
    ``ON DELETE SET NULL`` (NOT cascade): a purged fact leaves an orphan row
    (``document_fact_id`` NULL) that the next reconcile pass deletes from the
    calendar and removes. ``synced_obligation_date`` + ``synced_summary`` are the
    last-pushed values, compared each pass to decide create-vs-update-vs-noop.
    """
    __tablename__ = "obligation_calendar_events"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    document_fact_id = Column(Integer, ForeignKey("document_facts.id", ondelete="SET NULL"), nullable=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    calendar = Column(String(64), nullable=False)
    event_id = Column(String(256), nullable=False)
    synced_obligation_date = Column(Date, nullable=True)
    synced_summary = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_utcnow)
    updated_at = Column(DateTime, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        # One event per (fact, user). NULLs are distinct in Postgres, so orphan
        # rows (fact purged → SET NULL) coexist until the reconciler cleans them.
        UniqueConstraint("document_fact_id", "user_id", name="uq_obligation_calevent_fact_user"),
        # (user_id already indexed via the column's index=True — no extra index.)
    )


# ---------------------------------------------------------------------------
# Wissensbasis longitudinal substrate (platform-level provenance primitives)
# ---------------------------------------------------------------------------


class WBFieldProvenance(Base):
    """
    Snapshot-at-observation row pinning the exact value an external system
    returned for one field at one fetch time.

    Substrate for BaFin audit replay ("what did we know about REL-100 six
    months ago"). FK uses ON DELETE CASCADE; the legal_hold discrimination
    is enforced in Python by ``services/atom_purge_service.py``, which
    copies legal_hold=TRUE rows to ``WBFieldProvenanceArchive`` before
    issuing the atoms DELETE.

      - legal_hold = TRUE  → archived before atom purge (BaFin audit)
      - legal_hold = FALSE → deleted by CASCADE with the atom (GDPR Art. 17)

    Direct ``DELETE FROM atoms`` calls bypass this discrimination and are
    blocked by the lint at ``tests/backend/test_no_direct_atom_delete.py``.

    Writers go through Reva's truth-engine accumulator; the agent's
    ``on_pre_agent_context`` hook starts a ContextVar collector, every
    tool result extracts ``FieldProvenance`` records via the
    ``compact_mcp_result`` hook, and ``on_post_agent`` flushes them as
    a single batched INSERT in a background task (fire-and-forget — see
    ``wb_snapshot_writes_total`` Prometheus counter for completeness
    measurement).
    """
    __tablename__ = "wb_field_provenance"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    atom_id = Column(String(36), ForeignKey("atoms.atom_id", ondelete="CASCADE"), nullable=True)
    source_type = Column(String(32), nullable=False)
    source_id = Column(String(512), nullable=False)
    field_path = Column(String(256), nullable=False)
    snapshot_value_json = Column(JSON, nullable=False)
    fetched_at = Column(DateTime(timezone=True), nullable=False)
    req_id = Column(String(8), nullable=True)
    legal_hold = Column(Boolean, nullable=False, default=False)

    __table_args__ = (
        Index("idx_wb_fp_lookup", "source_type", "source_id", "field_path"),
        Index("idx_wb_fp_atom_id", "atom_id"),
    )


class WBFieldProvenanceArchive(Base):
    """
    Append-only audit archive for snapshots that outlive their atom.

    Populated by ``services/atom_purge_service.py`` before it issues a
    ``DELETE FROM atoms``: legal_hold=TRUE rows in ``wb_field_provenance``
    are copied here (atom_id stripped — the atom is about to be gone),
    then the atom DELETE cascades through and wipes the live table.

    The archive survives until a future legal-hold-release path
    (out of scope; ships when BaFin retention windows expire).
    """
    __tablename__ = "wb_field_provenance_archive"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    original_atom_id = Column(String(36), nullable=True)
    source_type = Column(String(32), nullable=False)
    source_id = Column(String(512), nullable=False)
    field_path = Column(String(256), nullable=False)
    snapshot_value_json = Column(JSON, nullable=False)
    fetched_at = Column(DateTime(timezone=True), nullable=False)
    req_id = Column(String(8), nullable=True)
    archived_at = Column(DateTime(timezone=True), nullable=False)
    archive_reason = Column(String(64), nullable=False)

    __table_args__ = (
        Index("idx_wb_fpa_lookup", "source_type", "source_id", "field_path"),
    )


class WBEventLog(Base):
    """
    Ordered event stream extracted from tool results that carry
    activity logs / phase histories.

    Substrate for vN+1 process-conformance evaluation: comparing actual
    release execution against an idealized markdown model. Ships empty
    in this sprint — ingestion writers land alongside the conformance
    evaluator in vN+1.
    """
    __tablename__ = "wb_event_log"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    source_type = Column(String(32), nullable=False)
    source_id = Column(String(512), nullable=False)
    event_type = Column(String(64), nullable=False)
    event_at = Column(DateTime(timezone=True), nullable=False)
    payload_json = Column(JSON, nullable=False)
    ingested_at = Column(DateTime(timezone=True), nullable=False)
    req_id = Column(String(8), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "source_type", "source_id", "event_type", "event_at",
            name="uq_wb_el_dedup",
        ),
        Index("idx_wb_el_source_order", "source_type", "source_id", "event_at"),
    )


class WBRetrospectiveAnnotation(Base):
    """
    Per-atom retrospective annotation ("what went well", "improvement",
    "blocker", "followup").

    Substrate for vN+1 retrospective aggregation. Ships empty — capture
    surface (UI + agent skill) lands alongside the aggregator. Cascades
    with atom purge: retrospective notes are non-audit, can be discarded
    on GDPR Art. 17 deletion.
    """
    __tablename__ = "wb_retrospective_annotation"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    atom_id = Column(String(36), ForeignKey("atoms.atom_id", ondelete="CASCADE"), nullable=False)
    annotation_key = Column(String(64), nullable=False)
    annotation_value = Column(Text, nullable=False)
    author_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)

    __table_args__ = (
        Index("idx_wb_ra_atom", "atom_id"),
    )


class PeerUser(Base):
    """
    A paired remote Renfield peer — the asker-side record of another
    Renfield we can federate queries to.

    One row per (local_user, remote_pubkey). The remote pubkey is the
    stable identifier; display_name is cosmetic (set by the local user,
    changeable). transport_config carries {endpoint_url, transport,
    tls_fingerprint, relay_via}. revoked_at is set when the local user
    unpairs — the row stays for audit, but federated queries to it return
    401 afterwards.

    Design ref: second-brain-circles v2 pairing protocol, § Pairing
    Handshake State Machine. F2 of the federation lanes.
    """
    __tablename__ = "peer_users"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    circle_owner_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    # 32-byte Ed25519 pubkey, stored as 64-char hex for SQL-friendliness.
    remote_pubkey = Column(String(64), nullable=False)
    remote_display_name = Column(String(255), nullable=False)
    # The remote's user_id on their own Renfield — cosmetic; real identity
    # is the pubkey. Useful for display ("Mom @ mom's-renfield").
    #
    # 🛑 "Cosmetic" was ASPIRATIONAL until 2026-10-27. Until then pairing wrote
    # this REMOTE integer into `circle_memberships.member_user_id`, a column
    # whose FK points at the LOCAL `users.id` — so it decided access. On a
    # household with users 1..8 it silently bound a grant to local user 1; on
    # xidra, which only has user 1, the first real pairing died on a foreign-key
    # violation. The grant now lives in `granted_tier` below and this column is
    # finally what the comment always claimed. NEVER route authorization
    # through it again. See F-ID-3 / BL-0135.
    remote_user_id = Column(Integer, nullable=True)

    #: The name the far INSTANCE goes by -- next to `remote_display_name`,
    #: which is the PERSON who paired there. NULL until the far side has sent
    #: one in a verified attachment (pairing, query or ping); an older far side
    #: never does. Labels then show the person alone; only the peers page
    #: data carries the endpoint host instead, flagged as unverified.
    #:
    #: 🛑 DISPLAY TEXT ONLY. Never an identifier, a lookup key, or part of a
    #: tool/server name (`peer_<id>` stays). Written only from
    #: `services.federation_instance_name.verify_name_attachment`.
    remote_instance_name = Column(String(64), nullable=True)

    #: The circle tier THIS instance grants the peer at pairing time
    #: (0 self ... 4 public). It is a property of the PAIRING, not of a
    #: membership between two local people -- confusing the two was the bug.
    #:
    #: 🛑 The ladder runs against intuition: a SMALLER number grants MORE
    #: (`granted_tier <= atom.circle_tier`). 0 would open everything, 4 only
    #: public rows. The default is therefore 4, the narrowest tier -- a peer
    #: that comes into existence through a gap without an explicit grant sees
    #: nothing. 0 is refused outright (``MIN_PEER_GRANTED_TIER``, CHECK
    #: ``ck_peer_users_granted_tier``): self stays the owner's.
    granted_tier = Column(Integer, nullable=False, server_default="4", default=4)

    # {endpoint_url, transport, tls_fingerprint, relay_via}
    transport_config = Column(JSON, nullable=False, default=dict)

    paired_at = Column(DateTime, default=_utcnow, nullable=False)
    last_seen_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True, index=True)

    __table_args__ = (
        # Same local user can't pair twice with the same remote pubkey.
        # Re-pairing after revocation goes through unrevoke or delete+create.
        Index("uq_peer_users_owner_pubkey", "circle_owner_id", "remote_pubkey", unique=True),
        # Verify-signature lookups pivot on remote_pubkey across all owners.
        Index("idx_peer_users_pubkey", "remote_pubkey"),
        # Never "self" (tier 0) to another instance. Same name and expression
        # as in `pc20261130_peer_tier_floor`.
        CheckConstraint("granted_tier BETWEEN 1 AND 4", name="ck_peer_users_granted_tier"),
    )

    owner = relationship("User", foreign_keys=[circle_owner_id])


class FederationUserLink(Base):
    """Cross-instance person link for person-scoped federation (F-ID-1).

    Maps an opaque per-(peer, person) ``querier_ref`` token to a LOCAL user.
    The SAME table serves both perspectives of a pairing:
      - As RESPONDER: (peer_id, querier_ref) -> local_user_id. An incoming
        federated query carrying ``querier_ref`` is served AS ``local_user_id``
        with full circle reach — NOT the peer-scoped public/guest fallback.
      - As ASKER: (peer_id, local_user_id) -> querier_ref. When ``local_user_id``
        federates a query to ``peer_id``, the outgoing envelope carries the ref.

    ``querier_ref`` is a shared opaque token agreed at link time; it is NOT the
    raw remote user id (avoids the multi-peer integer-collision class). A NULL
    ``local_user_id`` (owner deleted, ON DELETE SET NULL) demotes the link to
    unmapped → fallback (fail-closed). Design:
    docs/design/federation-identity-mapping.md.
    """
    __tablename__ = "federation_user_links"

    id = Column(Integer, primary_key=True, index=True)
    peer_id = Column(
        Integer, ForeignKey("peer_users.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    querier_ref = Column(String(128), nullable=False)
    local_user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    created_by = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    created_at = Column(DateTime, default=_utcnow, nullable=False)

    __table_args__ = (
        # Responder lookup + one local user per ref per peer.
        Index("uq_fed_user_links_peer_ref", "peer_id", "querier_ref", unique=True),
        # Asker lookup (peer, local user) -> ref.
        Index("ix_fed_user_links_peer_local", "peer_id", "local_user_id"),
    )

    peer = relationship("PeerUser", foreign_keys=[peer_id])


class FederationQueryLog(Base):
    """
    Asker-side audit row for each federated query.

    One row per `FederationQueryAsker.query_peer` lifecycle: initiate →
    poll → finalize. Written by `_execute_federation_streaming` in
    mcp_client after the asker's terminal yield, so revoked peers,
    HTTP errors, and signature failures are all captured.

    Privacy: rows are strictly scoped to `user_id` (the asker). The
    responder has no visibility into this log — responder-side audit
    (who asked me) is a separate future feature. `query_text` and
    `answer_excerpt` are stored because a user-facing "what did I ask"
    feed needs them; both are truncated at write to bound row size.

    Retention: a lifecycle task prunes rows older than
    `FEDERATION_AUDIT_RETENTION_DAYS` (default 90). `peer_user_id` is
    nullable + FK-ON-DELETE-SET-NULL so unpairing doesn't cascade-delete
    historical queries; `peer_pubkey_snapshot` + `peer_display_name_snapshot`
    preserve who we asked even after the peer_users row is gone.

    Design ref: F4d of the v2 federation lanes.
    """
    __tablename__ = "federation_query_log"

    # NO `index=True`: the column is the primary key and already carries its
    # UNIQUE index. `index=True` would build a second, non-unique index on the
    # same column next to it -- pure write cost. Measured 2026-09-25:
    # `create_all` produced 25 such duplicates that NO instance has;
    # production never ran with them.
    id = Column(Integer, primary_key=True)
    # No single-column index on user_id — the composite
    # `idx_fed_audit_user_initiated` covers `WHERE user_id = ?` queries
    # via the leading-column rule.
    # 🛑 Nullable since `pc20261114_fed_log_user_null`, for ONE kind of row: a
    # revocation record (`direction='revoke'`) carries no `user_id`. Those rows
    # are never pruned, and this foreign key has no delete rule -- filed under
    # an account they would make it undeletable for good. Query rows always
    # carry the account (CHECK `ck_fed_query_log_user_or_revoke` below); the
    # delete rule is deliberately left as it is, so an
    # account that still has query rows is refused like any other that holds
    # data (`api/routes/users.py::delete_user`).
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    # Nullable because peer_users can be deleted while audit survives.
    peer_user_id = Column(
        Integer, ForeignKey("peer_users.id", ondelete="SET NULL"), nullable=True,
    )
    # Snapshots — the peer's identity AT THE TIME of the query. If the
    # display name changes later or the row is deleted, this still shows
    # what the user saw when they asked.
    peer_pubkey_snapshot = Column(String(64), nullable=False)
    peer_display_name_snapshot = Column(String(255), nullable=False)
    # The instance part of the label shown AT THE TIME of the query: the
    # verified instance name, NULL when there was none -- never the endpoint
    # host (rows written before 2026-11-15 may still hold one; they are not
    # rewritten). A snapshot like the two above, in a column of its own so
    # the person's name is not rewritten.
    # 🛑 Nullable and never backfilled: rows from before 2026-11-13 did not
    # record it, and the view shows the person's name alone for them rather
    # than looking up today's name for a query of back then.
    peer_instance_name_snapshot = Column(String(64), nullable=True)

    # The asker's own request_id (uuid-ish string from /initiate).
    request_id = Column(String(64), nullable=True, index=True)

    # The user's question. Truncated at write to MAX_QUERY_TEXT_LEN chars.
    query_text = Column(Text, nullable=False)

    initiated_at = Column(DateTime, default=_utcnow, nullable=False)
    finalized_at = Column(DateTime, nullable=True)

    # Locked vocabulary: success | expired | failed | unknown. Wider than
    # FEDERATION_PROGRESS_LABELS on purpose — this captures the asker's
    # terminal determination, not the responder's progress label.
    final_status = Column(String(16), nullable=False)
    # Whether the responder's Ed25519 signature AND pair-anchor both
    # validated. False on terminal paths that never reached verification
    # (HTTP error, revoked peer, timeout) as well as on explicit failure.
    verified_signature = Column(Boolean, nullable=False, default=False)

    # Truncated final answer for at-a-glance display. None on failure paths.
    answer_excerpt = Column(Text, nullable=True)
    # Error text on non-success paths. None on success.
    error_message = Column(Text, nullable=True)
    # "asked" = this instance asked, "answered" = it answered.
    # 🛑 Until 2026-10-29 ONLY the asker side wrote (a single caller in
    # `mcp_client.py`); legacy rows are therefore all "asked" -- not a default
    # but the truth.
    direction = Column(String(8), nullable=False, server_default="asked",
                       default="asked")
    # WHICH identity the answer rested on: "mapped" (the linked person, full
    # own reach) or "peer_tier" (as a foreign instance, only the granted tier).
    # 🛑 Nullable: legacy rows and asker rows do NOT know it, and that should stay
    # visible. A default would report ignorance as fact.
    identity_basis = Column(String(16), nullable=True)

    __table_args__ = (
        # Primary list query: "my queries, newest first".
        Index("idx_fed_audit_user_initiated", "user_id", "initiated_at"),
        # Per-peer filter: "show me everything I've asked Mom".
        Index("idx_fed_audit_user_peer", "user_id", "peer_pubkey_snapshot"),
        # `user_id` is nullable for revocation rows ONLY. Same name and
        # expression as in `pc20261114_fed_log_user_null`.
        CheckConstraint(
            "direction = 'revoke' OR user_id IS NOT NULL",
            name="ck_fed_query_log_user_or_revoke",
        ),
    )

    user = relationship("User", foreign_keys=[user_id])
    peer = relationship("PeerUser", foreign_keys=[peer_user_id])


class IngestCredential(Base):
    """One machine credential per pushing integration (folder/email ingest).

    Replaces the single shared ``SystemSetting`` token, which had three
    problems: it was stored in the CLEAR, every client of a route presented the
    SAME string (so none could be revoked alone and the backend could not tell
    who pushed), and it existed in three hand-synchronised places.

    Mirrors the ``satellites`` table (``pc20260624_satellite_enrollment``),
    which already solves per-device machine credentials here: bcrypt hash only,
    never the plaintext; ``revoked_at`` + ``is_enabled`` for independent
    revocation; ``last_authenticated_at`` to make "is this still in use?"
    observable rather than a guess.

    **Tokens are self-identifying** — ``rfi.<client_id>.<secret>``. The client_id
    rides in the token so verification is ONE row lookup plus ONE bcrypt, not a
    bcrypt round against every credential. That is both faster and safer: the
    naive walk costs N bcrypt rounds per rejected token, which is a cheap
    denial-of-service for anyone who can reach the push endpoint.

    See ``docs/design/ingest-credentials.md``.
    """

    __tablename__ = "ingest_credentials"

    id = Column(Integer, primary_key=True)
    # Opaque, operator-chosen, appears IN the token: [a-z0-9][a-z0-9-]{0,63}
    client_id = Column(String(64), nullable=False, unique=True, index=True)
    label = Column(String(200), nullable=False)
    # Which push route this credential may use: folder_ingest | email_ingest
    route = Column(String(32), nullable=False, index=True)
    # bcrypt. NEVER the plaintext — that is returned once, at mint time only.
    token_hash = Column(String(255), nullable=False)
    # Provenance only: who minted it. The credential belongs to the instance and
    # outlives that account (pc20261119_fk_rules_to_model, #1588).
    created_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    rotated_at = Column(DateTime, nullable=True)
    # Stamped on every successful push. This is what makes retiring the legacy
    # shared token an observation instead of a guess.
    last_authenticated_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)
    is_enabled = Column(Boolean, nullable=False, default=True, server_default="true")

    # Server-authoritative sphere routing (Phase 4). NULL => use the global
    # folder_ingest_* configuration, so existing credentials are unchanged.
    # The client never SENDS these; they are read from the row it authenticated
    # as, so a stolen token cannot pick an owner, raise a tier, or file
    # elsewhere. Mirrors email-ingest's per-mailbox routing.
    owner = Column(String(100), nullable=True)      # username or numeric id
    tier = Column(SmallInteger, nullable=True)      # circle tier 0-4
    kb_name = Column(String(200), nullable=True)


class DocumentProcessingHistory(Base):
    """
    Audit row for every ingestion attempt against a Document.

    State machine:
        (none) ──open()──> processing ──close_success()──> completed
                                       └─close_failure()──> failed

    Zombie rows: a process crash between ``open()`` and ``close_*()`` leaves
    ``status='processing'`` indefinitely. Cleaned up by the (deferred) startup
    sweep PR. Until that ships, ``has_force_ocr_succeeded(doc_id)`` filters
    on ``status='completed'`` and correctly ignores zombies.

    Writes are managed by ``services/document_processing_history.py`` via the
    ``track()`` async context manager. Do NOT write rows directly from
    application code — use the service.

    See ``alembic/versions/pc20260530_document_processing_history.py`` for the
    schema rationale, CHECK constraints, partial-unique constraint that makes
    the migration backfill idempotent, and the partial index that accelerates
    the script's hot query.
    """
    __tablename__ = "document_processing_history"

    id = Column(BigInteger, primary_key=True)
    document_id = Column(
        Integer,
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )

    started_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    finished_at = Column(DateTime(timezone=True), nullable=True)

    # status: pending|processing|completed|failed (enforced by CHECK constraint).
    # Keep VARCHAR for project precedent (Document.status is also VARCHAR), but
    # always write via the ProcessingStatus enum in the service.
    status = Column(String(20), nullable=False)

    # Always populated. Legacy backfill rows = false (initial_ingest by
    # definition does not pass a force flag).
    force_ocr = Column(Boolean, nullable=False)

    # Nullable: legacy backfill rows + any caller that doesn't know.
    # Values set by document_processor: 'docling' (standard convert) |
    # 'docling_full_page_ocr' (forced full-page OCR) | 'poppler_text_layer'
    # (chunked from the poppler text layer on a font-decode failure) |
    # legacy 'easyocr'. Free text (no CHECK) — purely audit/display, no
    # consumer branches on the value.
    ocr_engine = Column(String(50), nullable=True)

    chunks_produced = Column(Integer, nullable=True)
    chunks_dropped_low_quality = Column(Integer, nullable=True)

    # trigger: initial_ingest|user_reindex|script_purge|startup_sweep
    # (enforced by CHECK constraint). Write via ProcessingTrigger enum.
    trigger = Column(String(30), nullable=False)

    error_message = Column(Text, nullable=True)

    # Future-extensible bag for fields we don't know we need yet (e.g.,
    # per-engine timing, OCR confidence percentiles). JSONB on Postgres.
    extra = Column(JSON, nullable=False, default=dict)

    document = relationship("Document", foreign_keys=[document_id])

    # Constraints + indexes — declared here (not only in the alembic migration)
    # so that the test fixture's ``Base.metadata.create_all`` builds a schema
    # that matches the live alembic-managed DB. Without this, CHECK constraint
    # tests and the partial-unique idempotence guarantee would silently pass
    # on the test harness but fire only against the real DB.
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','processing','completed','failed')",
            name="chk_dph_status",
        ),
        CheckConstraint(
            "trigger IN ('initial_ingest','user_reindex','script_purge','startup_sweep')",
            name="chk_dph_trigger",
        ),
        Index(
            "idx_dph_document_force_ocr_status",
            "document_id", "force_ocr", "status",
            postgresql_where=sa_text("force_ocr = true AND status = 'completed'"),
        ),
        Index(
            "uq_dph_initial_ingest_per_doc",
            "document_id",
            unique=True,
            postgresql_where=sa_text("trigger = 'initial_ingest'"),
        ),
    )


# ==========================================================================
# Backwards-compat re-exports from ha_glue.models.database
# ==========================================================================
#
# Phase 1 Week 1 — the HA-specific models were moved to
# `ha_glue/models/database.py` to establish a clean platform vs ha-glue
# boundary for the open-source extraction. These re-exports keep the
# legacy `from models.database import Room` import path working so
# consumer files (api/routes/rooms.py, services/presence_service.py,
# etc.) don't need to change in the same commit.
#
# TODO(phase1-week4): remove these re-exports once every consumer has
# migrated to `from ha_glue.models.database import ...` AND the CI lint
# rule that forbids platform → ha_glue imports is in place. See
# `docs/architecture/renfield-platform-boundary.md` in the parent Reva
# repo for the rollout plan.
#
# Implementation note — module-level `__getattr__` instead of a tail
# try/except block. The earlier shape of this file used a top-level
# `from ha_glue.models.database import Room, ...` wrapped in
# try/except. That has a circular-init failure mode: if a consumer
# imports `from ha_glue.models.database import X` BEFORE anything has
# touched `models.database`, then ha_glue.models.database starts
# loading, hits its own `from models.database import Base`, models.database
# starts loading, hits the tail re-export, tries to import from a
# half-loaded ha_glue.models.database, raises ImportError on the
# missing class, the except swallows it, and models.database finishes
# loading WITHOUT the re-exported names. Subsequent
# `from models.database import Room` then fails.
#
# Module-level `__getattr__` (PEP 562) avoids this entirely. The
# import from ha_glue.models.database happens lazily, on the first
# attribute access — by which time both modules are fully loaded and
# there's no partial-init state to trip over.
#
# Platform-only deployments (no ha_glue): a missing `ha_glue` package
# raises a clean `ModuleNotFoundError` at the consumer's import site,
# clearly naming the missing package. No silent failures.

_HA_GLUE_REEXPORT_NAMES = frozenset({
    "DEFAULT_CAPABILITIES",
    "DEVICE_TYPE_SATELLITE",
    "DEVICE_TYPE_WEB_BROWSER",
    "DEVICE_TYPE_WEB_KIOSK",
    "DEVICE_TYPE_WEB_PANEL",
    "DEVICE_TYPE_WEB_TABLET",
    "DEVICE_TYPES",
    "OUTPUT_TYPE_AUDIO",
    "OUTPUT_TYPE_VISUAL",
    "OUTPUT_TYPES",
    "CameraEvent",
    "HomeAssistantEntity",
    "PaperlessAuditResult",
    "PresenceEvent",
    "RadioFavorite",
    "Room",
    "RoomDevice",
    "RoomOutputDevice",
    "RoomSatellite",
    "Satellite",
    "SatelliteFleetState",
    "UserBleDevice",
    "UserBleIrk",
})


def __getattr__(name: str):
    """Lazily re-export ha-glue model classes for backwards compatibility.

    Triggered only when a caller does `from models.database import X`
    or `models.database.X` for a name that isn't already in the module
    namespace. Defers the `from ha_glue.models.database import ...`
    until both modules are fully loaded, sidestepping the partial-init
    cycle that a tail-of-file try/except produces.
    """
    if name not in _HA_GLUE_REEXPORT_NAMES:
        raise AttributeError(f"module 'models.database' has no attribute {name!r}")
    from ha_glue.models import database as _hg
    try:
        return getattr(_hg, name)
    except AttributeError as exc:
        # ha_glue is loaded but the symbol isn't there — propagate as
        # AttributeError, not as a misleading "package missing" error.
        raise AttributeError(
            f"models.database compat re-export: name {name!r} not found in "
            f"ha_glue.models.database (module loaded but symbol missing)"
        ) from exc
