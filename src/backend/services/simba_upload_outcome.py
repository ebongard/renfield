"""Settle Simba uploads whose outcome is unknown, by asking the portal.

The simba MCP works through its calls one at a time. When several uploads are
confirmed in a row, the later ones outlive our call timeout while they are still
queued there -- and then land. A timeout is therefore no failure: the proposal
stays ``uploading`` (nobody can send it again) and this task looks it up.

    found in the portal   -> uploaded
    anything else         -> stays as it is, asked again next run

Not finding it never reopens a proposal: the MCP says "no documents" just the same
when the portal's list had not loaded, and a transfer cannot be withdrawn. What
stays unclear is the owner's to decide (``decide_unknown`` in simba_ingest_review).
Read-only towards Simba.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, time, timedelta
from pathlib import Path

from loguru import logger
from sqlalchemy import func, select

from models.database import SIMBA_PROPOSAL_UPLOADED, SIMBA_PROPOSAL_UPLOADING, SimbaIngestProposal
from services.database import AsyncSessionLocal
from services.simba_ingest_review import _inner, _utcnow, mark_uploaded
from services.simba_portal_limits import portal_filename
from utils.config import settings
from utils.log_safety import error_text_without_content

#: Younger claims may still be a confirm that is waiting for its answer.
CHECK_AFTER = timedelta(minutes=2)
#: The portal is searched through a browser, behind whatever is queued there.
LOOKUP_TIMEOUT_SECONDS = 120.0
_DAY = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")


async def _search(mcp_manager, contains: str) -> list[dict]:
    """The portal's rows for a search text. None at all is no proof of absence."""
    try:
        result = await mcp_manager.execute_tool(
            "mcp.simba.list_transfers", {"contains": contains, "limit": 50},
            truncate=False, call_timeout=LOOKUP_TIMEOUT_SECONDS,
        )
    except Exception as e:
        logger.warning(f"simba-outcome: portal lookup failed: {error_text_without_content(e)}")
        return []
    if not result or not result.get("success"):
        return []
    rows = _inner(result).get("zeilen")
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _fold(text: str) -> str:
    return unicodedata.normalize("NFC", text).strip().casefold()


def _days(cells: list[str]) -> list[date]:
    days = []
    for cell in cells:
        if m := _DAY.fullmatch(cell):
            try:
                days.append(date(int(m[3]), int(m[2]), int(m[1])))
            except ValueError:
                continue
    return days


def _is_this_upload(row: dict, filename: str, description: str, since: date) -> bool:
    """Same file name, same description, handed over on or after
    the day we sent it. Compared by cell, not by column name: the grid's headings
    are shifted against its cells."""
    cells = [str(v).strip() for v in row.values()]
    folded = {_fold(c) for c in cells}
    # As sent; an upload from before names were cleaned went out under its own.
    if folded.isdisjoint({_fold(portal_filename(filename)), _fold(filename)}):
        return False
    if _fold(description) not in folded:
        return False
    return any(day >= since for day in _days(cells))


async def _in_portal(
    mcp_manager, filename: str, description: str | None, since: date, twins: int = 0,
) -> bool:
    """Whether the portal lists this upload; False also means "could not tell".

    ``twins``: other proposals that look the same in the portal. Each needs a row of
    its own before a row can count as this upload."""
    if not (description or "").strip():
        return False  # a file name alone does not identify a document
    searches = [Path(portal_filename(filename)).stem, description.strip()]
    for text in dict.fromkeys(s for s in searches if s):
        found = await _search(mcp_manager, text)
        if sum(_is_this_upload(r, filename, description, since) for r in found) > twins:
            return True
    return False


async def _twins(db, upload) -> int:
    """Other proposals sent under the same name and description since that day."""
    p = SimbaIngestProposal
    since = datetime.combine(upload.started.date(), time.min)
    rows = await db.execute(
        select(p.filename, p.upload_description).where(
            p.id != upload.id,
            p.status.in_((SIMBA_PROPOSAL_UPLOADING, SIMBA_PROPOSAL_UPLOADED)),
            func.coalesce(p.resolved_at, p.upload_started_at, p.created_at) >= since,
        )
    )
    return sum(
        _fold(portal_filename(name)) == _fold(portal_filename(upload.filename))
        # Sent before descriptions were kept: it may be a twin.
        and (not description or _fold(description) == _fold(upload.description or ""))
        for name, description in rows
    )


async def settle_unknown_uploads(mcp_manager) -> str | None:
    if not settings.folder_ingest_simba_enabled or mcp_manager is None:
        return None
    uploaded = unknown = 0
    async with AsyncSessionLocal() as db:
        p = SimbaIngestProposal
        sent = (
            await db.execute(
                select(
                    p.id, p.filename, p.upload_description.label("description"),
                    func.coalesce(p.upload_started_at, p.created_at).label("started"),
                )
                .where(p.status == SIMBA_PROPOSAL_UPLOADING)
                .order_by(p.id)
            )
        ).all()
        # No transaction stays open while the portal is searched.
        await db.commit()
        for upload in sent:
            age = _utcnow() - upload.started
            if age < CHECK_AFTER:
                continue
            twins = await _twins(db, upload)
            await db.commit()
            if await _in_portal(
                mcp_manager, upload.filename, upload.description, upload.started.date(), twins,
            ):
                uploaded += await mark_uploaded(db, upload.id, started=upload.started)
            else:
                unknown += 1
    if not (uploaded or unknown):
        return None
    logger.info(f"simba-outcome: uploaded={uploaded} unknown={unknown}")
    return f"{uploaded} in Simba bestätigt, {unknown} noch ungeklärt"
