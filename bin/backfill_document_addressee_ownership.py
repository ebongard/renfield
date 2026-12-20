#!/usr/bin/env python3
"""
Give every auto-ingested document to the person it is addressed to (#1850).

Thin CLI over ``services.document_addressee.backfill_addressee_ownership``: the
same rule the ``post_document_ingest`` hook applies to new documents. For every
completed watch-folder / scanner / mailbox document (and their PDF-split
children) the recipient facts are matched against the people of the instance by
first + last name or an admin-maintained alias (normalised, exact): the first
addressee becomes the owner, the others get a grant; no match = the admin
account; an ambiguous one = the admin account plus a review on /brain/review;
every admin reaches every such document through a role-following grant. A
document whose addressee already holds the same file stays where it is and the
addressee gets a grant on it. A moved document's knowledge graph and contact
points are derived again under the new owner (an LLM run per moved document --
use --limit to pace it).

ALWAYS --dry-run first and let the owner approve the counts. It prints COUNTS
only (how many documents go to which user id, how many have no match, how many
are ambiguous, the ids of the documents the addressee already holds) -- never a
name, a title or a file name -- and writes nothing.

Idempotent: a re-run converges and changes nothing more. A document somebody
moved by hand after the rule ran keeps its owner. There is no --revert: the
provisional owner a document had before is not recorded anywhere (every such
document was the ingest credential's), so a reverse run could only guess.

Needs the migration pc20261220b_addressee_ownership. The ingest flag
INGEST_ADDRESSEE_OWNERSHIP_ENABLED is NOT required for a backfill.

Usage:
    python bin/backfill_document_addressee_ownership.py --dry-run
    python bin/backfill_document_addressee_ownership.py --commit
    python bin/backfill_document_addressee_ownership.py --commit --limit 50
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Mapping
from pathlib import Path

# --- backend import path (identical block in every bin/backfill_*.py) ---------------
# These scripts are copied into the backend pod on their own, so this cannot live in a
# shared module: it is what makes the shared modules importable in the first place.


def _find_backend_dir(
    script: Path, env: Mapping[str, str] = os.environ, image_root: Path = Path("/app")
) -> Path:
    """The Renfield backend root: ``$RENFIELD_BACKEND_DIR`` (exclusive when set), else
    the repo layout ``bin/../src/backend``, else the image layout ``/app``."""
    override = env.get("RENFIELD_BACKEND_DIR")
    candidates = (
        [Path(override)] if override
        else [script.resolve().parent.parent / "src" / "backend", image_root]
    )
    for candidate in candidates:
        if (candidate / "services" / "__init__.py").is_file() and (candidate / "utils" / "config.py").is_file():
            return candidate
    print(
        f"{script.name}: Renfield backend not found (tried: {', '.join(map(str, candidates))}). "
        "Set RENFIELD_BACKEND_DIR to the directory holding services/ and utils/ "
        "(repo: src/backend, image: /app).",
        file=sys.stderr,
    )
    raise SystemExit(2)


_BACKEND = _find_backend_dir(Path(__file__))
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
# --- end backend import path ---------------------------------------------------------
from services.database import AsyncSessionLocal
from services.document_addressee import backfill_addressee_ownership

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("backfill_document_addressee_ownership")


async def _run(*, commit: bool, limit: int | None) -> int:
    async with AsyncSessionLocal() as db:
        totals = await backfill_addressee_ownership(db, commit=commit, limit=limit)
    tag = "" if commit else " (DRY-RUN -- no writes)"
    logger.info("Done%s: %d documents, %d failed", tag, totals.documents, totals.failed)
    logger.info("By result: %s", dict(sorted(totals.by_status.items())))
    logger.info("By owner user id: %s", dict(sorted(totals.by_owner.items())))
    logger.info("Skipped / not moved: %s", dict(sorted(totals.skipped.items())))
    logger.info(
        "%s: %d, kept a hand-set owner: %d, co-addressee grants: %d",
        "Moved" if commit else "Would move", totals.moved, totals.kept_manual, totals.grants,
    )
    logger.info(
        "Addressee already holds the file (stays, addressee granted): %d, doc ids: %s",
        len(totals.target_duplicate_ids), totals.target_duplicate_ids,
    )
    if commit:
        logger.info(
            "Reviews opened: %d, re-derived under the new owner: %d",
            totals.reviews_opened, totals.rederived,
        )
    return 1 if totals.failed else 0


def main() -> int:
    p = argparse.ArgumentParser(description="Give auto-ingested documents to their addressee.")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Count only; no writes.")
    mode.add_argument("--commit", action="store_true", help="Apply the rule.")
    p.add_argument("--limit", type=int, default=None, help="Cap the number of documents.")
    args = p.parse_args()
    return asyncio.run(_run(commit=args.commit, limit=args.limit))


if __name__ == "__main__":
    raise SystemExit(main())
