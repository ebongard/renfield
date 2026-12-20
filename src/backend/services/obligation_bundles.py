"""The obligations of ONE document belong together (#1742).

An auto-ingested bill or contract can carry dozens of dated obligations (one
per installment, per meter, per clause). One reminder, one calendar entry and
one digest line per obligation flooded the owner; a document is the unit the
owner acts on. So:

- the deadline notifier sends ONE reminder per document and scan, listing every
  deadline of it that reached a new milestone (ordered by date);
- the weekly digest lists ONE entry per document with its deadlines by date;
- the calendar sync puts AUTO-INGESTED documents (watch folder, mailbox) into
  the calendar with ONE event for the earliest open deadline instead of one per
  obligation. A self-uploaded document keeps one event per obligation.

A bundle NAMES its next :data:`NAMED_PER_DOCUMENT` deadlines and counts the
rest ("und N weitere Fristen in <document>"), pointing at the deadlines view --
a display choice: every obligation stays stored, listed there and counted in
the payload. Spoken, a bundle names only its next deadline and the count.

Pure helpers plus the SQL fragments that tell an auto-ingested document and a
document's display name.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any, TypeVar

from models.database import EMAIL_INGEST_SOURCE, FOLDER_INGEST_SOURCE

# services.folder_ingest.IngestStatus.INGESTED -- not imported: that module pulls
# the whole ingest pipeline (RAG, Redis, task queue) into the obligation jobs.
# tests/backend/test_obligation_bundles.py pins the two together.
EMAIL_LEDGER_INGESTED = "ingested"

T = TypeVar("T")

# How many deadlines of one document a reminder or digest entry names; the
# rest is a count. Up to this many, a bundle reads as before (all named).
NAMED_PER_DOCUMENT = 3

# The document's display name (generated title -> title -> file name); ``d``
# is the ``documents`` alias of the surrounding query.
DISPLAY_NAME_SQL = "COALESCE(d.generated_title, d.title, d.filename)"


def display_name(value: object) -> str:
    """A display name on one line (a generated title may hold line breaks)."""
    return " ".join(str(value or "").split()) or "Dokument"

# A document came in unattended: from a watch folder or a mailbox
# (``documents.source``, the mailbox value since #1850), or -- for documents
# mailed before that -- from a mailbox by an ``email_ingest_log`` row whose push
# CREATED it, status ``ingested``. A row with
# status ``duplicate`` points at a document that was already there (uploaded by
# hand, then mailed): that one did not come by mail. A PDF-split child counts
# like its parent. ``d`` is the ``documents`` alias of the surrounding query.
AUTO_INGEST_SQL = (
    "(d.source IN (:folder_source, :email_source) OR EXISTS ("
    "SELECT 1 FROM email_ingest_log el WHERE el.status = :email_ingested "
    "AND (el.document_id = d.id OR el.document_id = d.split_from_document_id)))"
)
AUTO_INGEST_PARAMS = {
    "folder_source": FOLDER_INGEST_SOURCE, "email_source": EMAIL_INGEST_SOURCE,
    "email_ingested": EMAIL_LEDGER_INGESTED,
}


def group_by_document(rows: Iterable[T], document_of: Callable[[T], Any]) -> list[list[T]]:
    """``rows`` grouped by document, in the order each document first appears
    (rows sorted by date → the document with the earliest deadline first, each
    group still by date). A row without a document stays a group of its own."""
    groups: dict[Any, list[T]] = {}
    for i, row in enumerate(rows):
        doc = document_of(row)
        groups.setdefault(("doc", doc) if doc is not None else ("alone", i), []).append(row)
    return list(groups.values())
