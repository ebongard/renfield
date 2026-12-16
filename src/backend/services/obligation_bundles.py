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

Pure helpers plus the one SQL fragment that tells an auto-ingested document.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any, TypeVar

from models.database import FOLDER_INGEST_SOURCE

T = TypeVar("T")

# A document came in unattended: from a watch folder (``documents.source``), or
# from a mailbox (an ``email_ingest_log`` row -- email ingest records no source
# on the document). A PDF-split child counts like its parent. ``d`` is the
# ``documents`` alias of the surrounding query; binds ``:folder_source``.
AUTO_INGEST_SQL = (
    "(d.source = :folder_source OR EXISTS ("
    "SELECT 1 FROM email_ingest_log el "
    "WHERE el.document_id = d.id OR el.document_id = d.split_from_document_id))"
)
AUTO_INGEST_PARAMS = {"folder_source": FOLDER_INGEST_SOURCE}


def group_by_document(rows: Iterable[T], document_of: Callable[[T], Any]) -> list[list[T]]:
    """``rows`` grouped by document, in the order each document first appears
    (rows sorted by date → the document with the earliest deadline first, each
    group still by date). A row without a document stays a group of its own."""
    groups: dict[Any, list[T]] = {}
    for i, row in enumerate(rows):
        doc = document_of(row)
        groups.setdefault(("doc", doc) if doc is not None else ("alone", i), []).append(row)
    return list(groups.values())
