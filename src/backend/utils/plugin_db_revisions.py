"""Read the revisions stored in Alembic version tables, straight from the database.

    python -m utils.plugin_db_revisions <version_table> [<version_table> ...]
    python - <version_table> ...  < utils/plugin_db_revisions.py     (see below)

Prints one line per table and a closing line, so a caller can tell "the table
holds nothing" from "the probe died":

    RENFIELD_PLUGIN_DB table=alembic_version_rental revs=rental_0001
    RENFIELD_PLUGIN_DB table=alembic_version_other revs=
    RENFIELD_PLUGIN_DB_OK tables=2

``revs`` is empty when the table does not exist or is empty (the chain was
never applied) and holds several comma-separated ids for a forked table.

SELF-CONTAINED ON PURPOSE. ``bin/deploy-production.sh`` pipes this very file
into the backend pod that is STILL RUNNING the previous image, to read a
plugin's revision from the live database before the rollout. That pod may
predate this file and may not carry the plugin at all, so the script uses only
what every backend image has: SQLAlchemy, the database driver and
``utils.config.settings``. Do not import anything else of the project here
(the log sink in the ``__main__`` block is optional for that reason).
"""

from __future__ import annotations

import asyncio
import re
import sys

_TABLE = re.compile(r"[a-z_][a-z0-9_]{0,62}")


class InvalidTableName(ValueError):
    pass


async def read_revisions(tables: list[str], database_url: str | None = None) -> dict[str, list[str]]:
    """``{table: [version_num, ...]}`` for each table; ``[]`` where it is absent or empty."""
    for table in tables:
        # The name goes into the statement as an identifier; nothing but a
        # plain lowercase name gets that far.
        if not _TABLE.fullmatch(table):
            raise InvalidTableName(table)
    if not tables:
        return {}

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    if database_url is None:
        from utils.config import settings

        database_url = settings.database_url
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    result: dict[str, list[str]] = {}
    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            for table in tables:
                exists = (
                    await connection.execute(text("SELECT to_regclass(:name)"), {"name": f'"{table}"'})
                ).scalar()
                if exists is None:
                    result[table] = []
                    continue
                rows = await connection.execute(
                    text(f'SELECT version_num FROM "{table}" ORDER BY version_num')
                )
                result[table] = [str(row[0]) for row in rows]
    finally:
        await engine.dispose()
    return result


def format_lines(revisions: dict[str, list[str]]) -> list[str]:
    lines = [f"RENFIELD_PLUGIN_DB table={table} revs={','.join(revs)}" for table, revs in revisions.items()]
    lines.append(f"RENFIELD_PLUGIN_DB_OK tables={len(revisions)}")
    return lines


def main(argv: list[str] | None = None) -> int:
    tables = list(dict.fromkeys(sys.argv[1:] if argv is None else argv))
    try:
        revisions = asyncio.run(read_revisions(tables))
    except InvalidTableName as exc:
        print(f"invalid version table name: {exc}", file=sys.stderr)
        return 2
    print("\n".join(format_lines(revisions)))
    return 0


if __name__ == "__main__":
    # A process of its own: give it the sink that prints no variable values
    # (`utils.config` logs through loguru while it loads). The one project
    # import besides the settings, and optional -- a pod older than the sink
    # runs the probe without it.
    try:
        from utils.log_safety import install_log_sink

        install_log_sink("WARNING")
    except ImportError:
        pass
    sys.exit(main())
