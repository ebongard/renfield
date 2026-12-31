"""Obligation-deadline notifier — Schicht A proactive deadline reminders.

Turns dated ``document_facts`` obligations into owner-targeted reminders. Design
per the cross-model learning ``schicht-a-obligations-source-of-truth`` (which
overrides the earlier ``schicht-a-reminder-durability``):

  * Obligations (``document_facts``) ARE the scheduling source of truth — we do
    NOT pre-materialize ``Reminder`` rows or reuse the chat-reminder loop
    (``check_due_reminders`` fires every overdue deadline at once on restart =
    back-fire storm, broadcasts to the whole household = privacy breach vs
    ``circle_tier``, and has no row lock).
  * ONE daily idempotent scan computes the single current lead-time milestone per
    obligation and fires it once, recording a ``(fact, owner, milestone)`` row in
    the ``obligation_acknowledgements`` ledger so a pod restart / re-run never
    re-fires it. The scan surviving restarts is the safety property (the
    missed-deadline scar).
  * **Owner-targeted**: each reminder is addressed to the obligation's owner
    (``atoms.owner_user_id``) with ``target_user_id`` + ``privacy="personal"``.
    NOTE: whether per-user targeting is actually enforced on delivery depends on
    the delivery layer — the ha_glue WS push currently only privacy-gates TTS,
    not the WS broadcast, so on a household with shared display devices a
    personal reminder can still reach other devices. Enabling this notifier in a
    multi-user household needs the WS-delivery privacy gate first (see TODOS.md).
  * **Legal-gate kinds** (Widerspruch/Einspruch/Klage) are notified too (they're
    the most important to surface) but flagged human-gated → the message points
    at ``/brain/review`` and urgency is raised; the notifier never auto-acts.
  * A user ``"confirmed"`` ack (the agenda's Bestätigen) suppresses all further
    milestones for that obligation.
  * **One reminder per document** (#1742, ``services/obligation_bundles``): the
    obligations of one document that reach a new milestone in the same scan go
    out as ONE reminder -- an auto-ingested bill with 300 installments is one
    reminder, not 300. It names the next three by date and counts the rest
    ("und N weitere Fristen in <document>"; the bell links to the deadlines
    view); spoken, only the next one and the count. The ledger stays per
    obligation and milestone; up to three due obligations read as before, one
    gets exactly the message it always got.

**Plugin obligations (#1748).** A plugin contributes deadlines that have no
``document_facts`` row through the ``collect_obligations`` hook
(``services/obligation_plugin_sources``). They get their OWN pass
(:meth:`ObligationDeadlineNotifier.run_plugin_for_user`), run by
``scan_all_users`` AFTER every document pass, so a slow or failing plugin can
neither break nor delay a document reminder. Same milestones, same window,
same delivery; the ledger is ``obligation_plugin_reminders`` —
``(user, source, item_key, milestone)``. No hook registered = no second pass.

Delivery reuses :class:`NotificationService` (persist + hook delivery) with its
content dedup switched off (``dedup=False``): the ledger is the dedup. It
degrades gracefully when ``proactive_enabled`` is off or no ha_glue delivery
hook is registered (the notification is persisted, just not broadcast).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import (
    DOC_FACT_CATEGORY_OBLIGATION,
    OBLIGATION_MILESTONE_CONFIRMED,
    ObligationAcknowledgement,
    ObligationPluginReminder,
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

# Lead-time milestones (days before the printed Frist) the scan fires, plus the
# implicit "due" (==0) and "overdue" (<0) buckets. ASCENDING so
# current_milestone() returns the SINGLE most-urgent current bucket — first
# enable on an obligation already 2 days out fires only "3d", never 14d+7d+3d at
# once (the back-fire-storm failure mode).
_LEAD_DAYS = (1, 3, 7, 14)
_MAX_LEAD = _LEAD_DAYS[-1]

# pg_advisory_lock namespace (int4); objid is the user_id. Distinct from the KG
# reconciler's 0x4B47 so the two daily per-user scans never share a lock slot.
_NOTIFIER_LOCK_NS = 0x4F42  # "OB"

EVENT_TYPE = "obligation.deadline"
SOURCE = "obligation_notifier"


def current_milestone(days_until: int) -> str | None:
    """The single lead-time bucket an obligation is in *now*, or None if it is
    still further out than the largest lead milestone.

    Monotonic as the Frist approaches (14d → 7d → 3d → 1d → due → overdue) and
    returns exactly ONE bucket, so the notifier fires at most one reminder per
    obligation per scan and a first run never back-fires every already-crossed
    milestone.
    """
    if days_until < 0:
        return "overdue"
    if days_until == 0:
        return "due"
    for t in _LEAD_DAYS:  # ascending: smallest (most urgent) matching bucket wins
        if days_until <= t:
            return f"{t}d"
    return None


@dataclass
class NotifyReport:
    user_id: int
    scanned: int = 0
    notified: int = 0
    skipped_confirmed: int = 0
    skipped_ledger: int = 0
    errors: int = 0
    notes: list[str] = field(default_factory=list)


def _build_message(*, kind: str, days_until: int, ob_date: date,
                   amount_value: Any, amount_currency: str | None,
                   legal_gate: bool) -> tuple[str, str, str]:
    """(title, message, urgency) for one obligation reminder, in German.

    urgency: ``critical`` for legal-gate, overdue, or due/1-day items; ``info``
    otherwise. The message is owner-private (``privacy="personal"`` upstream).
    """
    date_str = ob_date.strftime("%d.%m.%Y")
    title = f"Frist: {kind}"
    if days_until < 0:
        body = f"Überfällige Frist: „{kind}“ war am {date_str} fällig."
    elif days_until == 0:
        body = f"Heute fällig: „{kind}“ ({date_str})."
    elif days_until == 1:
        body = f"Morgen fällig: „{kind}“ ({date_str})."
    else:
        body = f"„{kind}“ ist in {days_until} Tagen fällig ({date_str})."

    if amount_value is not None:
        cur = (amount_currency or "").strip()
        body += f" Betrag: {amount_value}{(' ' + cur) if cur else ''}."

    if legal_gate:
        body += " ⚑ Rechtliche Frist — bitte in /brain/review bestätigen."
        urgency = "critical"
    elif days_until <= 1:
        urgency = "critical"
    else:
        urgency = "info"
    return title, body, urgency


def _due_phrase(days_until: int, ob_date: date) -> str:
    date_str = ob_date.strftime("%d.%m.%Y")
    if days_until < 0:
        return f"überfällig seit {date_str}"
    if days_until == 0:
        return f"heute fällig ({date_str})"
    if days_until == 1:
        return f"morgen fällig ({date_str})"
    return f"in {days_until} Tagen fällig ({date_str})"


def _build_bundle_message(
    items: list[dict[str, Any]], document_name: str = "",
) -> tuple[str, str, str, str | None]:
    """(title, message, urgency, spoken) for SEVERAL due obligations of one
    document, German. ``items`` sorted by date; each has kind, days_until,
    ob_date, amount_value, amount_currency, legal_gate. The next
    NAMED_PER_DOCUMENT are named, the rest counted with the document's name;
    ``spoken`` (the TTS text) names only the next one and the count -- None
    when nothing is counted (the message is spoken as before)."""
    n = len(items)
    title = f"Fristen: {n} aus einem Dokument"
    lines = [f"{n} Fristen aus einem Dokument:"]
    for it in items[:NAMED_PER_DOCUMENT]:
        line = f"• „{it['kind']}“ {_due_phrase(it['days_until'], it['ob_date'])}"
        if it["amount_value"] is not None:
            cur = (it["amount_currency"] or "").strip()
            line += f", Betrag: {it['amount_value']}{(' ' + cur) if cur else ''}"
        if it["legal_gate"]:
            line += " ⚑"
        lines.append(line)
    rest = n - NAMED_PER_DOCUMENT
    spoken = None
    if rest > 0:
        noun = "weitere Frist" if rest == 1 else "weitere Fristen"
        lines.append(f"und {rest} {noun} in „{display_name(document_name)}“ — alle in der Fristen-Ansicht.")
        first = items[0]
        others = n - 1
        spoken = (f"Nächste Frist: „{first['kind']}“ {_due_phrase(first['days_until'], first['ob_date'])}"
                  f" … und {others} {'weitere Frist' if others == 1 else 'weitere Fristen'}.")
    legal = any(it["legal_gate"] for it in items)
    if legal:
        lines.append("⚑ Rechtliche Frist — bitte in /brain/review bestätigen.")
    urgency = "critical" if legal or min(it["days_until"] for it in items) <= 1 else "info"
    return title, "\n".join(lines), urgency, spoken


class ObligationDeadlineNotifier:
    """Daily owner-targeted obligation-deadline scan + notified-ledger."""

    def __init__(self, db: AsyncSession):
        self.db = db

    def _window(self, today: date) -> tuple[date, date]:
        """[min_date, max_date] the scan considers: from ``overdue_grace`` days
        in the past (so a just-passed Frist still fires its one "overdue") to the
        largest lead milestone in the future (beyond which there is no bucket)."""
        from datetime import timedelta
        grace = max(0, settings.obligation_notifier_overdue_grace_days)
        return today - timedelta(days=grace), today + timedelta(days=_MAX_LEAD)

    async def list_owner_user_ids(self, *, today: date | None = None) -> list[int]:
        """Owners with ≥1 dated obligation in the active window — the per-user
        scheduler iterates only these, not the whole user table."""
        today = today or date.today()
        min_date, max_date = self._window(today)
        rows = await self.db.execute(
            text(
                "SELECT DISTINCT a.owner_user_id "
                "FROM document_facts df JOIN atoms a ON a.atom_id = df.atom_id "
                "WHERE df.category = :ob AND df.obligation_date IS NOT NULL "
                "AND df.obligation_date >= :min_date AND df.obligation_date <= :max_date"
            ),
            {"ob": DOC_FACT_CATEGORY_OBLIGATION, "min_date": min_date, "max_date": max_date},
        )
        return [int(r[0]) for r in rows.fetchall()]

    async def run_for_user(self, user_id: int, *, today: date | None = None) -> NotifyReport:
        """One scan pass for a user, serialized per-user by a non-blocking
        advisory lock (an overlapping run is a no-op). The lock lives on a
        DEDICATED connection because :meth:`NotificationService.process_webhook`
        commits ``self.db`` mid-pass, which can return self.db's connection to the
        pool — a session-level lock on self.db would not survive that.
        """
        report = NotifyReport(user_id=user_id)
        today = today or date.today()
        return await self._locked(user_id, report, lambda: self._scan_pass(user_id, today, report))

    async def run_plugin_for_user(
        self,
        user_id: int,
        *,
        today: date | None = None,
        collector: PluginObligationCollector | None = None,
    ) -> NotifyReport:
        """One pass over the obligations PLUGINS contribute for this user
        (#1748), under the same per-user lock as the document pass. Pass the
        run's shared ``collector`` so a handler that timed out for one user is
        not asked again for the next."""
        report = NotifyReport(user_id=user_id)
        today = today or date.today()
        collector = collector or PluginObligationCollector()
        return await self._locked(
            user_id, report, lambda: self._plugin_pass(user_id, today, report, collector)
        )

    async def _locked(self, user_id: int, report: NotifyReport, run_pass) -> NotifyReport:
        dialect = self.db.bind.dialect.name if self.db.bind is not None else ""
        if dialect != "postgresql":
            return await run_pass()

        lock_engine = _resolve_lock_engine(self.db.bind)
        if lock_engine is None:  # no async connectable → run unlocked (single daily scheduler)
            return await run_pass()

        async with lock_engine.connect() as lock_conn:
            got = (await lock_conn.execute(
                text("SELECT pg_try_advisory_lock(:ns, :uid)"),
                {"ns": _NOTIFIER_LOCK_NS, "uid": user_id},
            )).scalar()
            if not got:
                report.notes.append("skipped: another notifier run holds this user's lock")
                return report
            try:
                return await run_pass()
            finally:
                await lock_conn.execute(
                    text("SELECT pg_advisory_unlock(:ns, :uid)"),
                    {"ns": _NOTIFIER_LOCK_NS, "uid": user_id},
                )

    async def _scan_pass(self, user_id: int, today: date, report: NotifyReport) -> NotifyReport:
        min_date, max_date = self._window(today)
        rows = (await self.db.execute(
            text(
                "SELECT df.id, df.kind, df.obligation_date, df.legal_gate, "
                f"      df.amount_value, df.amount_currency, df.document_id, {DISPLAY_NAME_SQL} "
                "FROM document_facts df JOIN atoms a ON a.atom_id = df.atom_id "
                "JOIN documents d ON d.id = df.document_id "
                "WHERE a.owner_user_id = :uid AND df.category = :ob "
                "  AND df.obligation_date IS NOT NULL "
                "  AND df.obligation_date >= :min_date AND df.obligation_date <= :max_date "
                f"{led_by_xml_sql()}"
                "ORDER BY df.obligation_date ASC, df.id"
            ),
            {"uid": user_id, "ob": DOC_FACT_CATEGORY_OBLIGATION,
             "min_date": min_date, "max_date": max_date},
        )).fetchall()
        if not rows:
            return report

        # Preload this user's acks for the scanned facts in one query → in-memory
        # confirmed/ledger checks (no per-obligation round-trip).
        fact_ids = [int(r[0]) for r in rows]
        ack_rows = (await self.db.execute(
            text(
                "SELECT document_fact_id, milestone FROM obligation_acknowledgements "
                "WHERE user_id = :uid AND document_fact_id = ANY(:ids)"
            ),
            {"uid": user_id, "ids": fact_ids},
        )).fetchall()
        acks: set[tuple[int, str]] = {(int(fid), ms) for fid, ms in ack_rows}

        notifier_svc = NotificationService(self.db)
        # One reminder per document and scan (rows by date → the document with
        # the earliest deadline first, each group by date).
        for group in group_by_document(rows, lambda r: int(r[6])):
            document_id = int(group[0][6])
            due: list[dict[str, Any]] = []
            for r in group:
                report.scanned += 1
                fact_id = int(r[0])
                if (fact_id, OBLIGATION_MILESTONE_CONFIRMED) in acks:
                    report.skipped_confirmed += 1
                    continue
                ob_date: date = r[2]
                days_until = (ob_date - today).days
                ms = current_milestone(days_until)
                if ms is None:
                    continue  # still further out than the largest lead bucket
                if (fact_id, ms) in acks:
                    report.skipped_ledger += 1
                    continue
                due.append({
                    "fact_id": fact_id, "milestone": ms, "kind": str(r[1]),
                    "days_until": days_until, "ob_date": ob_date, "legal_gate": bool(r[3]),
                    "amount_value": r[4], "amount_currency": r[5],
                })
            if not due:
                continue
            try:
                await self._notify_document(
                    notifier_svc, user_id, document_id, due, report, document_name=group[0][7])
                await self._record_all(user_id, [(it["fact_id"], it["milestone"]) for it in due])
                acks.update((it["fact_id"], it["milestone"]) for it in due)
            except Exception as e:  # one bad document must not abort the user
                report.errors += 1
                logger.warning(
                    f"Obligation notifier: document {document_id} failed: {error_text_without_content(e)}"
                )
        return report

    async def _notify_document(
        self, notifier_svc: NotificationService, user_id: int, document_id: int,
        due: list[dict[str, Any]], report: NotifyReport, *, document_name: str = "",
    ) -> None:
        """ONE reminder for the due obligations of one document. A single one
        keeps the per-obligation message and payload it always had."""
        spoken = None
        if len(due) == 1:
            it = due[0]
            title, body, urgency = _build_message(
                kind=it["kind"], days_until=it["days_until"], ob_date=it["ob_date"],
                amount_value=it["amount_value"], amount_currency=it["amount_currency"],
                legal_gate=it["legal_gate"],
            )
            data: dict[str, Any] = {
                "document_fact_id": it["fact_id"],
                "document_id": document_id,
                "milestone": it["milestone"],
                "legal_gate": it["legal_gate"],
                "obligation_date": it["ob_date"].isoformat(),
            }
        else:
            title, body, urgency, spoken = _build_bundle_message(due, document_name)
            # Content-free: ids, milestones and dates only.
            data = {
                "document_id": document_id,
                "document_fact_ids": [it["fact_id"] for it in due],
                "milestones": [it["milestone"] for it in due],
                "legal_gate": any(it["legal_gate"] for it in due),
                "obligation_date": due[0]["ob_date"].isoformat(),
                "obligation_count": len(due),
            }
        try:
            await notifier_svc.process_webhook(
                event_type=EVENT_TYPE,
                title=title,
                message=body,
                urgency=urgency,
                source=SOURCE,
                privacy="personal",
                target_user_id=user_id,
                # The ledger rows and the per-user lock already make this
                # exactly-once. The content dedup would refuse the second of
                # two look-alike reminders and, with the ledger rows written,
                # lose those milestones for good (#1754).
                dedup=False,
                data=data,
                # Spoken: the next deadline and the count, not a list.
                tts_message=spoken,
            )
            report.notified += 1
        except ValueError as e:
            # Only the user's own feedback suppression is left. It is recorded
            # like a sent reminder, or every scan would retry.
            report.notes.append(f"document {document_id}: suppressed ({e})")

    async def _record_all(self, user_id: int, rows: list[tuple[int, str]]) -> None:
        """The ledger rows of one reminder, in one commit; on a unique race
        (a concurrent run recorded some) row by row."""
        for fact_id, milestone in rows:
            self.db.add(ObligationAcknowledgement(
                document_fact_id=fact_id, user_id=user_id, milestone=milestone,
            ))
        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            for fact_id, milestone in rows:
                await self._record(user_id, fact_id, milestone)

    async def _record(self, user_id: int, fact_id: int, milestone: str) -> None:
        """Insert the (fact, user, milestone) ledger row, tolerant of a unique
        race (the advisory lock already serializes per-user; this is defense)."""
        self.db.add(ObligationAcknowledgement(
            document_fact_id=fact_id, user_id=user_id, milestone=milestone,
        ))
        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()  # already recorded by a concurrent run


    async def _plugin_pass(
        self, user_id: int, today: date, report: NotifyReport,
        collector: PluginObligationCollector,
    ) -> NotifyReport:
        collected = await collector.collect(user_id, today)
        ledger_rows = (await self.db.execute(
            text(
                "SELECT source, item_key, milestone FROM obligation_plugin_reminders "
                "WHERE user_id = :uid"
            ),
            {"uid": user_id},
        )).fetchall()
        fired: set[tuple[str, str, str]] = {(s, k, ms) for s, k, ms in ledger_rows}

        # An obligation the plugin no longer returns is gone — and so is what
        # the core remembers about it. Only for a source that ANSWERED, whole:
        # a plugin that failed this time, or is not loaded, keeps its rows, or
        # its reminders would fire again once it is back.
        current = {(o.source, o.key) for o in collected.items}
        gone = {
            (s, k) for s, k, _ in fired
            if s in collected.answered_sources and (s, k) not in current
        }
        for source, key in sorted(gone):
            await self.db.execute(
                text(
                    "DELETE FROM obligation_plugin_reminders "
                    "WHERE user_id = :uid AND source = :s AND item_key = :k"
                ),
                {"uid": user_id, "s": source, "k": key},
            )
        if gone:
            await self.db.commit()

        min_date, max_date = self._window(today)
        notifier_svc = NotificationService(self.db)
        for ob in collected.items:
            if not (min_date <= ob.due <= max_date):
                continue
            report.scanned += 1
            try:
                days_until = (ob.due - today).days
                ms = current_milestone(days_until)
                if ms is None:
                    continue
                if (ob.source, ob.key, ms) in fired:
                    report.skipped_ledger += 1
                    continue

                title, body, urgency = _build_message(
                    kind=ob.title, days_until=days_until, ob_date=ob.due,
                    amount_value=None, amount_currency=None, legal_gate=False,
                )
                if ob.detail:
                    body += f" {ob.detail}"
                try:
                    await notifier_svc.process_webhook(
                        event_type=EVENT_TYPE,
                        title=title,
                        message=body,
                        urgency=urgency,
                        source=SOURCE,
                        privacy="personal",
                        target_user_id=user_id,
                        # As in the document pass: the ledger is the dedup.
                        dedup=False,
                        data={
                            "plugin_source": ob.source,
                            "plugin_key": ob.key,
                            "milestone": ms,
                            "obligation_date": ob.due.isoformat(),
                        },
                    )
                    report.notified += 1
                except ValueError as e:
                    # Only the user's own feedback suppression is left.
                    report.notes.append(f"{ob.source}/{ob.key} {ms}: suppressed ({e})")

                self.db.add(ObligationPluginReminder(
                    user_id=user_id, source=ob.source, item_key=ob.key, milestone=ms,
                ))
                try:
                    await self.db.commit()
                except Exception:
                    await self.db.rollback()  # already recorded by a concurrent run
                fired.add((ob.source, ob.key, ms))
            except Exception as e:  # one bad item must not abort the user
                report.errors += 1
                logger.warning(
                    f"Obligation notifier: plugin item {ob.source}/{ob.key} failed: "
                    f"{error_text_without_content(e)}"
                )
        return report


def _log_report(uid: int, report: NotifyReport, label: str = "") -> None:
    if report.notified or report.errors:
        logger.info(
            f"Obligation notifier user {uid}{label}: "
            f"notified={report.notified} skipped_confirmed={report.skipped_confirmed} "
            f"skipped_ledger={report.skipped_ledger} errors={report.errors}"
        )


async def scan_all_users() -> NotifyReport | None:
    """Scheduler entry point: per-user session + scan, mirroring the KG
    reconciler tick. Returns None (the per-user reports are logged)."""
    from services.database import AsyncSessionLocal

    async with AsyncSessionLocal() as enum_session:
        user_ids = await ObligationDeadlineNotifier(enum_session).list_owner_user_ids()
    for uid in user_ids:
        try:
            async with AsyncSessionLocal() as per_user_db:
                report = await ObligationDeadlineNotifier(per_user_db).run_for_user(uid)
                _log_report(uid, report)
        except Exception as e:
            logger.warning(f"Obligation notifier failed for user {uid}: {error_text_without_content(e)}")
    await scan_plugin_obligations()
    return None


async def scan_plugin_obligations() -> None:
    """Second phase of the scheduler run (#1748): the obligations plugins
    contribute, for every active user. Runs after ALL document passes and
    returns at once when no plugin registered the hook."""
    if not plugin_obligations_registered():
        return
    from services.database import AsyncSessionLocal

    async with AsyncSessionLocal() as enum_session:
        user_ids = await askable_user_ids(enum_session)
    collector = PluginObligationCollector()
    for uid in user_ids:
        try:
            async with AsyncSessionLocal() as per_user_db:
                report = await ObligationDeadlineNotifier(per_user_db).run_plugin_for_user(
                    uid, collector=collector,
                )
                _log_report(uid, report, " (plugin)")
        except Exception as e:
            logger.warning(
                f"Obligation notifier (plugin) failed for user {uid}: {error_text_without_content(e)}"
            )
