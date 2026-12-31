"""Weekly obligation digest — the safety floor under the per-milestone notifier.

The per-milestone notifier (``obligation_deadline_notifier``) only scans a bounded
window ``[today − overdue_grace, today + 14d]``, so a document OCR'd weeks after
its Frist is never scanned and its deadline is silently dropped. This digest is
the floor: once per ISO week it sends each owner ONE summary of every OPEN
obligation with **no lower date bound**, so late-extracted / very-overdue
deadlines still surface. (It cannot catch a *never-extracted* deadline — that
failure has to stay observable upstream, per the durability learning.)

Same design discipline as the notifier: obligations are the source of truth,
owner-targeted (``privacy="personal"``), per-user advisory lock, and a restart-
safe dedup — here a ``(user, ISO-week)`` row in ``obligation_digest_log`` so a
mid-week pod restart never re-sends. Gated on ``obligation_digest_enabled`` AND
``proactive_enabled`` (delivery runs through the proactive subsystem).

ONE entry per document (#1742, ``services/obligation_bundles``): a document
with several open obligations is one line naming its next three deadlines by
date and counting the rest ("und N weitere in <document>"), so an auto-ingested
bill with 300 installments does not bury everything else. The counts in the
summary stay per obligation.

Obligations a plugin contributes (#1748, ``services/obligation_plugin_sources``)
are listed in the same ONE summary, by title. The handler is asked after the
document query and is bounded by the collector's timeout; if it fails the
digest goes out with the document obligations alone.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import (
    DOC_FACT_CATEGORY_OBLIGATION,
    OBLIGATION_MILESTONE_CONFIRMED,
    ObligationDigestLog,
)
from services.e_invoice_pairs import led_by_xml_sql
from services.kg_reconciler_service import _resolve_lock_engine
from services.notification_service import NotificationService
from services.obligation_bundles import (
    DISPLAY_NAME_SQL,
    NAMED_PER_DOCUMENT,
    display_name,
    group_by_document,
)
from services.obligation_plugin_sources import (
    PluginObligationCollector,
    askable_user_ids,
    plugin_obligations_registered,
)
from utils.config import settings
from utils.log_safety import error_text_without_content

# pg_advisory_lock namespace (int4); objid is the user_id. Distinct from the
# notifier (0x4F42) and KG reconciler (0x4B47) so the daily/weekly scans never
# share a lock slot.
_DIGEST_LOCK_NS = 0x4F44  # "OD"

EVENT_TYPE = "obligation.digest"
SOURCE = "obligation_digest"

# How many entries (documents; a plugin obligation is an entry of its own) to
# name explicitly in the digest body before summarizing the rest as a count —
# keeps the message readable. A named document names its next
# ``NAMED_PER_DOCUMENT`` deadlines and counts the rest.
_MAX_LISTED = 5


def period_key(d: date) -> str:
    """ISO ``YYYY-Www`` for a date — the per-user weekly dedup key."""
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


@dataclass
class DigestReport:
    user_id: int
    sent: int = 0
    obligations: int = 0
    skipped_already_sent: bool = False
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _PluginEntry:
    """A plugin obligation (#1748) in the shape ``_build_digest`` reads from a
    ``document_facts`` row. The title takes the place of ``kind``; a plugin
    obligation carries no legal gate."""

    kind: str
    obligation_date: date
    legal_gate: bool = False
    document_id: int | None = None
    document_name: str | None = None


def _build_digest(obligations: list[Any], today: date) -> tuple[str, str]:
    """(title, message) for one user's weekly digest, German."""
    total = len(obligations)
    overdue = sum(1 for r in obligations if r.obligation_date < today)
    this_week = sum(1 for r in obligations if today <= r.obligation_date <= today + timedelta(days=7))
    legal = sum(1 for r in obligations if bool(r.legal_gate))

    noun = "offene Frist" if total == 1 else "offene Fristen"
    # The calendar week tells the reader which week a digest in the list is for.
    title = f"Wochenübersicht (KW {today.isocalendar()[1]:02d}): {total} {noun}"

    parts: list[str] = []
    summary = f"Du hast {total} {noun}"
    detail = []
    if overdue:
        detail.append(f"{overdue} überfällig")
    if this_week:
        detail.append(f"{this_week} diese Woche")
    if detail:
        summary += " (" + ", ".join(detail) + ")"
    summary += "."
    parts.append(summary)

    def item(r: Any) -> str:
        flag = " ⚑ rechtlich" if bool(r.legal_gate) else ""
        return f'„{r.kind}“ am {r.obligation_date.strftime("%d.%m.%Y")}{flag}'

    # ONE entry per document, its deadlines by date (#1742).
    entries = group_by_document(obligations, lambda r: getattr(r, "document_id", None))
    for group in entries[:_MAX_LISTED]:
        if len(group) == 1:
            parts.append(f"• {item(group[0])}")
        else:
            line = f"• {len(group)} Fristen aus einem Dokument: " + ", ".join(map(item, group[:NAMED_PER_DOCUMENT]))
            rest = len(group) - NAMED_PER_DOCUMENT
            if rest > 0:
                name = display_name(getattr(group[0], "document_name", None))
                line += f" und {rest} weitere in „{name}“"
            parts.append(line)
    if len(entries) > _MAX_LISTED:
        parts.append(_overflow_line(entries[_MAX_LISTED:]))

    if legal:
        parts.append("Rechtliche Fristen bitte in /brain/review bestätigen.")
    return title, "\n".join(parts)


def _overflow_line(rest: list[list[Any]]) -> str:
    """The count line for the entries not named. An entry is a document (its
    deadlines) or a plugin obligation (``document_id`` None, always alone)."""
    total = sum(len(g) for g in rest)
    if total == len(rest):
        return f"… und {total} weitere."
    documents = sum(1 for g in rest if getattr(g[0], "document_id", None) is not None)
    if documents == len(rest):
        where = "einem Dokument" if documents == 1 else f"{documents} Dokumenten"
    else:
        where = f"{len(rest)} Einträgen"
    return f"… und {total} weitere aus {where}."


class ObligationDigest:
    """Weekly owner-targeted open-obligation digest + per-week sent-marker."""

    def __init__(self, db: AsyncSession, *, collector: PluginObligationCollector | None = None):
        self.db = db
        self._collector = collector

    async def _plugin_entries(self, user_id: int, today: date) -> list[_PluginEntry]:
        """The user's plugin obligations up to the horizon (#1748) — like the
        document query without a lower date bound. Empty, without asking
        anybody, when no plugin registered the hook."""
        if not plugin_obligations_registered():
            return []
        # The two reads before this opened a transaction; a handler may take
        # seconds. End it first so the session does not sit idle in it.
        await self.db.commit()
        collector = self._collector or PluginObligationCollector()
        collected = await collector.collect(user_id, today)
        max_date = self._max_date(today)
        return [
            _PluginEntry(kind=o.title, obligation_date=o.due)
            for o in collected.items if o.due <= max_date
        ]

    def _max_date(self, today: date) -> date:
        horizon = max(0, settings.obligation_digest_horizon_days)
        return today + timedelta(days=horizon)

    # SELECT for a user's OPEN obligations: owner's, not confirmed, dated at or
    # before the horizon. NO lower bound — that is the whole point (overdue of
    # any age is included). Shared by list + scan.
    _OPEN_WHERE = (
        "df.category = :ob AND df.obligation_date IS NOT NULL "
        "AND df.obligation_date <= :max_date "
        "AND NOT EXISTS (SELECT 1 FROM obligation_acknowledgements oa "
        "                WHERE oa.document_fact_id = df.id AND oa.user_id = :uid "
        "                  AND oa.milestone = :confirmed)"
    )

    async def list_owner_user_ids(self, *, today: date | None = None) -> list[int]:
        """Owners with ≥1 open obligation in the horizon — the scheduler iterates
        only these."""
        today = today or date.today()
        rows = await self.db.execute(
            text(
                "SELECT DISTINCT a.owner_user_id "
                "FROM document_facts df JOIN atoms a ON a.atom_id = df.atom_id "
                f"WHERE {self._OPEN_WHERE.replace(':uid', 'a.owner_user_id')}"
            ),
            {"ob": DOC_FACT_CATEGORY_OBLIGATION, "max_date": self._max_date(today),
             "confirmed": OBLIGATION_MILESTONE_CONFIRMED},
        )
        return [int(r[0]) for r in rows.fetchall()]

    async def run_for_user(self, user_id: int, *, today: date | None = None) -> DigestReport:
        """One weekly digest pass for a user, serialized per-user by a
        non-blocking advisory lock (mirrors the notifier). The lock lives on a
        dedicated connection because ``process_webhook`` commits ``self.db``
        mid-pass."""
        report = DigestReport(user_id=user_id)
        today = today or date.today()
        dialect = self.db.bind.dialect.name if self.db.bind is not None else ""
        if dialect != "postgresql":
            return await self._digest_pass(user_id, today, report)

        lock_engine = _resolve_lock_engine(self.db.bind)
        if lock_engine is None:
            return await self._digest_pass(user_id, today, report)

        async with lock_engine.connect() as lock_conn:
            got = (await lock_conn.execute(
                text("SELECT pg_try_advisory_lock(:ns, :uid)"),
                {"ns": _DIGEST_LOCK_NS, "uid": user_id},
            )).scalar()
            if not got:
                report.notes.append("skipped: another digest run holds this user's lock")
                return report
            try:
                return await self._digest_pass(user_id, today, report)
            finally:
                await lock_conn.execute(
                    text("SELECT pg_advisory_unlock(:ns, :uid)"),
                    {"ns": _DIGEST_LOCK_NS, "uid": user_id},
                )

    async def _digest_pass(self, user_id: int, today: date, report: DigestReport) -> DigestReport:
        pk = period_key(today)
        already = (await self.db.execute(
            text("SELECT 1 FROM obligation_digest_log WHERE user_id = :uid AND period_key = :pk LIMIT 1"),
            {"uid": user_id, "pk": pk},
        )).first()
        if already is not None:
            report.skipped_already_sent = True
            return report

        rows = (await self.db.execute(
            text(
                "SELECT df.id, df.kind, df.obligation_date, df.legal_gate, df.document_id, "
                f"      {DISPLAY_NAME_SQL} AS document_name "
                "FROM document_facts df JOIN atoms a ON a.atom_id = df.atom_id "
                "JOIN documents d ON d.id = df.document_id "
                f"WHERE a.owner_user_id = :uid AND {self._OPEN_WHERE} "
                f"{led_by_xml_sql()}"
                "ORDER BY df.obligation_date ASC, df.id"
            ),
            {"uid": user_id, "ob": DOC_FACT_CATEGORY_OBLIGATION,
             "max_date": self._max_date(today), "confirmed": OBLIGATION_MILESTONE_CONFIRMED},
        )).fetchall()
        plugin_entries = await self._plugin_entries(user_id, today)
        if plugin_entries:
            # Stable: on the same day a document obligation stays in front.
            rows = sorted([*rows, *plugin_entries], key=lambda r: r.obligation_date)
        report.obligations = len(rows)
        if not rows:
            return report  # nothing open → no digest, no log row (re-checks next week)

        title, message = _build_digest(rows, today)
        try:
            await NotificationService(self.db).process_webhook(
                event_type=EVENT_TYPE,
                title=title,
                message=message,
                urgency="info",
                source=SOURCE,
                privacy="personal",
                target_user_id=user_id,
                # The week marker and the per-user lock already make this
                # exactly-once. A digest refused by the content dedup would
                # still be marked as sent for the week (#1754).
                dedup=False,
                data={"period_key": pk, "open_count": len(rows)},
            )
            report.sent = 1
        except ValueError as e:
            report.notes.append(f"digest suppressed ({e})")

        # The ValueError left is the user's own feedback suppression: mark the
        # week all the same, so it is not retried. Tolerant of a unique race.
        self.db.add(ObligationDigestLog(user_id=user_id, period_key=pk))
        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
        return report


async def scan_all_users() -> None:
    """Scheduler entry point: per-user session + digest pass."""
    from services.database import AsyncSessionLocal

    async with AsyncSessionLocal() as enum_session:
        user_ids = await ObligationDigest(enum_session).list_owner_user_ids()
        if plugin_obligations_registered():
            # A plugin's obligations have no row to enumerate owners from.
            known = set(user_ids)
            user_ids += [u for u in await askable_user_ids(enum_session) if u not in known]
    collector = PluginObligationCollector()
    for uid in user_ids:
        try:
            async with AsyncSessionLocal() as per_user_db:
                report = await ObligationDigest(per_user_db, collector=collector).run_for_user(uid)
                if report.sent:
                    logger.info(
                        f"Obligation digest user {uid}: sent ({report.obligations} open)"
                    )
        except Exception as e:
            logger.warning(f"Obligation digest failed for user {uid}: {error_text_without_content(e)}")
