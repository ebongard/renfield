"""
Intent Feedback Service — Semantic correction learning.

Stores user corrections for wrong intent classifications, agent tool choices,
and complexity detection. Uses pgvector embeddings for cosine similarity search
to inject relevant corrections as few-shot examples into future prompts.

Feedback types:
  - "intent": Wrong intent classification (Single-Intent path)
  - "agent_tool": Wrong tool choice in Agent Loop
  - "complexity": Wrong simple/complex classification
"""
import time

from loguru import logger
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import EMBEDDING_DIMENSION, IntentCorrection
from utils.config import settings
from utils.llm_client import get_embed_client
from utils.log_safety import logged_content

#: The types a correction of a chat answer is stored under. The chat menu has
#: always written "intent"; "agent_tool" is what the agent used to read alone,
#: so a correction made in the chat never reached a later agent turn.
TOOL_CORRECTION_TYPES = ("intent", "agent_tool")

_NO_TOOL_CHOICES = {
    "knowledge.ask": {"de": "die Suche in der Wissensbasis", "en": "the knowledge base search"},
    "general.conversation": {"de": "eine Antwort ohne Werkzeug", "en": "an answer without a tool"},
}


def corrected_choice(corrected_value: str, lang: str = "de") -> str:
    """What a stored correction names, in words the agent can act on.

    The menu groups the MCP tools by server and submits the server's FIRST
    tool as a stand-in (see `_tools_pinned_by_correction`), so an MCP value
    means the server, not that one tool. The two fixed entries of the menu
    name no tool at all.
    """
    if corrected_value in _NO_TOOL_CHOICES:
        return _NO_TOOL_CHOICES[corrected_value].get(lang) or _NO_TOOL_CHOICES[corrected_value]["de"]
    parts = corrected_value.split(".")
    if parts[0] == "mcp" and len(parts) >= 3:
        return (f"a tool of mcp.{parts[1]}" if lang == "en" else f"ein Werkzeug von mcp.{parts[1]}")
    return corrected_value


async def similar_tool_corrections(message: str, user_id: int | None) -> list[dict]:
    """The asker's stored corrections for a similar message, on its own session.

    Looked up once per turn, before the area question, and handed to the
    agent. Never raises: a turn must not fail because a correction could not
    be read.
    """
    try:
        from services.database import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            return await IntentFeedbackService(db).find_similar_corrections(
                message, feedback_type=TOOL_CORRECTION_TYPES, user_id=user_id,
            )
    except Exception as e:
        logger.warning(f"⚠️ Correction lookup failed: {type(e).__name__}")
        return []


class IntentFeedbackService:
    """
    Manages intent correction feedback and semantic matching.

    Stores corrections with embeddings, finds semantically similar past
    corrections, and formats them for prompt injection.
    """

    # Cache for correction counts (avoid DB query on every intent extraction)
    _count_cache: dict[str, tuple] = {}  # {feedback_type: (count, timestamp)}
    _CACHE_TTL = settings.intent_feedback_cache_ttl

    def __init__(self, db: AsyncSession):
        self.db = db
        self._ollama_client = None

    async def _get_ollama_client(self):
        """Lazy initialization of Ollama client for embeddings."""
        if self._ollama_client is None:
            self._ollama_client = get_embed_client()
        return self._ollama_client

    async def _get_embedding(self, text: str) -> list[float]:
        """Generate embedding using Ollama (nomic-embed-text, 768 dims)."""
        client = await self._get_ollama_client()
        response = await client.embeddings(
            model=settings.ollama_embed_model,
            prompt=text
        )
        return response.embedding

    async def _has_corrections(self, feedback_type: str) -> bool:
        """Quick check if any corrections exist (cached for performance)."""
        now = time.time()
        cached = self._count_cache.get(feedback_type)
        if cached and (now - cached[1]) < self._CACHE_TTL:
            return cached[0] > 0

        result = await self.db.execute(
            select(func.count(IntentCorrection.id))
            .where(IntentCorrection.feedback_type == feedback_type)
        )
        count = result.scalar() or 0
        IntentFeedbackService._count_cache[feedback_type] = (count, now)
        return count > 0

    # =========================================================================
    # Save
    # =========================================================================

    async def save_correction(
        self,
        message_text: str,
        feedback_type: str,
        original_value: str,
        corrected_value: str,
        user_id: int | None = None,
        context: dict | None = None,
    ) -> IntentCorrection:
        """
        Save a correction with embedding for future semantic matching.

        Args:
            message_text: Original user message
            feedback_type: "intent", "agent_tool", or "complexity"
            original_value: What the system chose
            corrected_value: What the user corrected to
            user_id: Optional user ID
            context: Optional additional context (agent steps, etc.)
        """
        embedding = None
        try:
            embedding = await self._get_embedding(message_text)
        except Exception as e:
            logger.warning(f"⚠️ Could not generate embedding for correction: {e}")

        correction = IntentCorrection(
            message_text=message_text,
            feedback_type=feedback_type,
            original_value=original_value,
            corrected_value=corrected_value,
            embedding=embedding,
            context=context,
            user_id=user_id,
        )
        self.db.add(correction)
        await self.db.commit()
        await self.db.refresh(correction)

        # Invalidate count cache
        IntentFeedbackService._count_cache.pop(feedback_type, None)

        logger.info(
            f"📝 Correction saved: {feedback_type} "
            f"'{original_value}' → '{corrected_value}' "
            f"for message: {logged_content(message_text)}"
        )
        return correction

    # =========================================================================
    # Find Similar
    # =========================================================================

    async def find_similar_corrections(
        self,
        message: str,
        feedback_type: str | tuple[str, ...],
        limit: int = 3,
        threshold: float | None = None,
        user_id: int | None = None,
    ) -> list[dict]:
        """
        Find semantically similar past corrections using cosine similarity.

        Args:
            message: Current user message to match against
            feedback_type: Filter by correction type; several types as a tuple
            limit: Max number of results
            threshold: Minimum cosine similarity (0-1)
            user_id: The asking user. With auth on only this user's own
                corrections match -- a match goes into the prompt with the
                start of the corrected message, so another user's row would
                leak that text. No user, or a device account, under auth on
                means no match (fail-closed). With auth off every row matches (one household
                identity, unchanged behaviour).

        Returns:
            List of dicts with message_text, original_value, corrected_value, similarity
        """
        if threshold is None:
            threshold = settings.intent_feedback_similarity_threshold

        owner_clause = ""
        owner_params: dict = {}
        if settings.auth_enabled:
            # The asker, not the raw account (#1568): a device account (room
            # panel, satellite) stands for every person in front of it, so its
            # corrections would reach whoever uses the device next. One place
            # for every caller.
            from services.conversation_service import prompt_asker
            asker = await prompt_asker(self.db, user_id)
            if asker is None:
                return []
            owner_clause = "AND user_id = :user_id"
            owner_params["user_id"] = asker

        # Early exit if no corrections exist
        types = [feedback_type] if isinstance(feedback_type, str) else list(feedback_type)
        if not any([await self._has_corrections(t) for t in types]):
            return []

        try:
            query_embedding = await self._get_embedding(message)
        except Exception as e:
            logger.warning(f"⚠️ Could not generate query embedding: {e}")
            return []

        embedding_str = f"[{','.join(map(str, query_embedding))}]"

        sql = text(f"""
            SELECT
                id,
                message_text,
                original_value,
                corrected_value,
                context,
                1 - (embedding <=> CAST(:embedding AS vector)) as similarity
            FROM intent_corrections
            WHERE feedback_type = ANY(:feedback_types)
              AND embedding IS NOT NULL
              {owner_clause}
            ORDER BY embedding::halfvec({EMBEDDING_DIMENSION}) <=> CAST(:embedding AS halfvec({EMBEDDING_DIMENSION}))
            LIMIT :limit
        """)

        result = await self.db.execute(sql, {
            "embedding": embedding_str,
            "feedback_types": types,
            "limit": limit,
            **owner_params,
        })
        rows = result.fetchall()

        corrections = []
        for row in rows:
            sim = float(row.similarity) if row.similarity else 0
            if sim >= threshold:
                corrections.append({
                    "id": row.id,
                    "message_text": row.message_text,
                    "original_value": row.original_value,
                    "corrected_value": row.corrected_value,
                    "context": row.context,
                    "similarity": round(sim, 3),
                })

        return corrections

    # =========================================================================
    # Format for Prompt Injection
    # =========================================================================

    def format_as_few_shot(self, corrections: list[dict], lang: str = "de") -> str:
        """
        Format intent corrections as few-shot examples for the intent prompt.

        Returns empty string if no corrections (placeholder cleanly empty).
        """
        if not corrections:
            return ""

        if lang == "en":
            header = "LEARNING EXAMPLES from previous corrections (use these to avoid repeating mistakes):"
            template = '- "{msg}" → Wrong: {orig} → Correct: {corr}'
        else:
            header = "LERNBEISPIELE aus früheren Korrekturen (nutze diese um Fehler nicht zu wiederholen):"
            template = '- "{msg}" → Falsch: {orig} → Richtig: {corr}'

        lines = [header]
        for c in corrections:
            lines.append(template.format(
                msg=c["message_text"][:80],
                orig=c["original_value"],
                corr=c["corrected_value"],
            ))

        return "\n".join(lines)

    def format_agent_corrections(self, corrections: list[dict], lang: str = "de") -> str:
        """
        Format agent tool corrections for the agent prompt.

        Returns empty string if no corrections.
        """
        if not corrections:
            return ""

        if lang == "en":
            header = "TOOL CORRECTIONS from previous queries (avoid these mistakes):"
            template, instead = '- For "{msg}": the right choice was {corr}', " instead of {orig}"
        else:
            header = "TOOL-KORREKTUREN aus früheren Anfragen (vermeide diese Fehler):"
            template, instead = '- Bei "{msg}": Richtig war {corr}', " statt {orig}"

        lines = [header]
        for c in corrections:
            line = template.format(
                msg=c["message_text"][:80],
                corr=corrected_choice(c["corrected_value"], lang),
            )
            # What the chat stores as the wrong choice is the ROLE of the turn
            # ("agent.<role>"), which is no tool the agent could avoid.
            original = c.get("original_value") or ""
            if original.startswith(("mcp.", "internal.")):
                line += instead.format(orig=original)
            lines.append(line)

        return "\n".join(lines)

    # =========================================================================
    # Complexity Override
    # =========================================================================

    async def check_complexity_override(
        self, message: str, user_id: int | None = None,
    ) -> bool | None:
        """
        Check if a similar message was corrected for complexity classification.

        Returns:
            True if corrected to "complex" (use Agent Loop)
            False if corrected to "simple" (use Single-Intent)
            None if no matching correction found
        """
        similar = await self.find_similar_corrections(
            message,
            feedback_type="complexity",
            limit=1,
            threshold=settings.intent_feedback_complexity_threshold,
            user_id=user_id,
        )
        if not similar:
            return None

        corrected = similar[0]["corrected_value"]
        if corrected == "complex":
            return True
        elif corrected == "simple":
            return False
        return None

    # =========================================================================
    # Admin Operations
    # =========================================================================

    async def list_corrections(
        self,
        feedback_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
        owner_id: int | None = None,
    ) -> list[dict]:
        """List corrections with optional type filter.

        ``owner_id`` set = only that user's corrections (the route sets it for
        a non-admin caller under auth on); None = all rows.
        """
        query = select(IntentCorrection).order_by(IntentCorrection.created_at.desc())

        if feedback_type:
            query = query.where(IntentCorrection.feedback_type == feedback_type)
        if owner_id is not None:
            query = query.where(IntentCorrection.user_id == owner_id)

        query = query.offset(offset).limit(limit)
        result = await self.db.execute(query)
        corrections = result.scalars().all()

        return [
            {
                "id": c.id,
                "message_text": c.message_text,
                "feedback_type": c.feedback_type,
                "original_value": c.original_value,
                "corrected_value": c.corrected_value,
                "context": c.context,
                "user_id": c.user_id,
                "created_at": c.created_at.isoformat() if c.created_at else None,
            }
            for c in corrections
        ]

    async def delete_correction(
        self, correction_id: int, owner_id: int | None = None,
    ) -> bool:
        """Delete a correction by ID.

        ``owner_id`` set = only a row of that user counts as found; another
        user's row reads as missing (no existence oracle).
        """
        query = select(IntentCorrection).where(IntentCorrection.id == correction_id)
        if owner_id is not None:
            query = query.where(IntentCorrection.user_id == owner_id)
        result = await self.db.execute(query)
        correction = result.scalar_one_or_none()
        if not correction:
            return False

        feedback_type = correction.feedback_type
        await self.db.delete(correction)
        await self.db.commit()

        # Invalidate cache
        IntentFeedbackService._count_cache.pop(feedback_type, None)
        return True

    async def get_correction_count(
        self, feedback_type: str | None = None, owner_id: int | None = None,
    ) -> int:
        """Get total correction count, optionally filtered by type and owner."""
        query = select(func.count(IntentCorrection.id))
        if feedback_type:
            query = query.where(IntentCorrection.feedback_type == feedback_type)
        if owner_id is not None:
            query = query.where(IntentCorrection.user_id == owner_id)

        result = await self.db.execute(query)
        return result.scalar() or 0
