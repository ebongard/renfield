"""The date window of a document search: the document's own date, or its upload day.

A period a user names ("invoices from 2025") means the DOCUMENT date
(``documents.document_date``, the date printed on the document). Only a
question about uploading means the upload day (``documents.created_at``).

A document without a derived date is NOT dropped by a document-date window:
10-13 % of the documents have none (measured 2026-12-22), and the upload day
is no substitute (its year differs from the document year in 48-76 % of the
dated ones). Such a document stays in the result; the caller marks it
"Datum unbekannt".

An empty window renders no SQL at all, so every caller that passes none runs
byte-identical SQL.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, fields
from datetime import date
from typing import Any

_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class DocumentDateWindow:
    """Inclusive bounds; each may be given alone."""

    date_from: date | None = None
    date_to: date | None = None
    added_after: date | None = None
    added_before: date | None = None

    def __bool__(self) -> bool:
        return any(getattr(self, f.name) is not None for f in fields(self))

    @property
    def filters_document_date(self) -> bool:
        return self.date_from is not None or self.date_to is not None

    @property
    def filters_upload(self) -> bool:
        return self.added_after is not None or self.added_before is not None

    @classmethod
    def from_params(cls, params: dict) -> tuple[DocumentDateWindow, str | None]:
        """Parse LLM-built tool params: ``(window, None)`` or ``(empty, error)``.

        An invalid day or a reversed window is an error for the model to fix,
        never silently ignored: an ignored window would answer a different
        question than the one asked.
        """
        values: dict[str, date | None] = {}
        for f in fields(cls):
            raw = params.get(f.name)
            if raw is None or raw == "":
                values[f.name] = None
                continue
            try:
                if not isinstance(raw, str) or not _ISO_DAY.match(raw.strip()):
                    raise ValueError
                values[f.name] = date.fromisoformat(raw.strip())
            except ValueError:
                return cls(), f"Parameter '{f.name}' must be a date YYYY-MM-DD, got '{raw}'"
        window = cls(**values)
        for low, high in (("date_from", "date_to"), ("added_after", "added_before")):
            lo, hi = values[low], values[high]
            if lo is not None and hi is not None and lo > hi:
                return cls(), f"Parameter '{low}' ({lo}) is after '{high}' ({hi})"
        return window, None

    def as_params(self) -> dict[str, str]:
        """The set bounds as ``{name: "YYYY-MM-DD"}`` -- echoed in tool results."""
        return {
            f.name: getattr(self, f.name).isoformat()
            for f in fields(self) if getattr(self, f.name) is not None
        }

    def sql(self, *, tz_name: str, alias: str = "d") -> tuple[str, dict[str, Any]]:
        """``("AND …", params)`` on the documents alias, or ``("", {})`` when empty.

        The upload day is the LOCAL day: ``created_at`` is stored as naive UTC,
        so an upload at 00:30 local time belongs to that day, not the one before.
        """
        parts: list[str] = []
        params: dict[str, Any] = {}
        if self.date_from is not None:
            parts.append(f"({alias}.document_date IS NULL OR {alias}.document_date >= :dw_date_from)")
            params["dw_date_from"] = self.date_from
        if self.date_to is not None:
            parts.append(f"({alias}.document_date IS NULL OR {alias}.document_date <= :dw_date_to)")
            params["dw_date_to"] = self.date_to
        if self.filters_upload:
            local_day = f"CAST(({alias}.created_at AT TIME ZONE 'UTC') AT TIME ZONE :dw_tz AS DATE)"
            params["dw_tz"] = tz_name
            if self.added_after is not None:
                parts.append(f"{local_day} >= :dw_added_after")
                params["dw_added_after"] = self.added_after
            if self.added_before is not None:
                parts.append(f"{local_day} <= :dw_added_before")
                params["dw_added_before"] = self.added_before
        if not parts:
            return "", {}
        return "\n            AND " + "\n            AND ".join(parts), params


def local_tz_name() -> str:
    """The household's timezone name, resolved like the daypart service."""
    from services.daypart_service import _resolve_tz

    return str(_resolve_tz())
