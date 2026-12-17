"""Builders for the plugin tests (#1742): a built UI directory as a plugin's
build would leave it, and a throwaway plugin package with an Alembic chain of
its own. Synthetic content only."""

from __future__ import annotations

import hashlib
import json
import textwrap
from pathlib import Path

ENTRY_SOURCE = "export default function Page() { return null; }\nexport const meta = { id: 'sample', apiVersion: 1 };\n"
CSS_SOURCE = "[data-renfield-plugin='sample'] { color: rebeccapurple; }\n"


def hashed_name(stem: str, extension: str, content: str) -> str:
    """``<stem>-<first 10 hex digits of the content's SHA-256><extension>``,
    the name the plugin SDK's build gives a file."""
    return f"{stem}-{hashlib.sha256(content.encode()).hexdigest()[:10]}{extension}"


ENTRY_FILE = hashed_name("plugin", ".js", ENTRY_SOURCE)
CSS_FILE = hashed_name("plugin", ".css", CSS_SOURCE)


def build_ui(directory: Path, plugin_id: str = "sample", **manifest_overrides) -> Path:
    """Write a built UI into ``directory`` and return it.

    ``manifest_overrides`` replace top-level manifest keys; a value of
    ``...`` (Ellipsis) removes the key.
    """
    directory.mkdir(parents=True, exist_ok=True)
    (directory / ENTRY_FILE).write_text(ENTRY_SOURCE)
    (directory / CSS_FILE).write_text(CSS_SOURCE)
    manifest = {
        "id": plugin_id,
        "version": "0.3.0",
        "api_version": 1,
        "entry": f"/api/plugins/{plugin_id}/ui/{ENTRY_FILE}",
        "css": f"/api/plugins/{plugin_id}/ui/{CSS_FILE}",
        "route": f"/plugins/{plugin_id}",
        "nav": {
            "label": {"de": "Beispiel-Erweiterung", "en": "Sample extension"},
            "icon": "puzzle",
            "section": "main",
        },
        "permission": f"{plugin_id}.use",
    }
    for key, value in manifest_overrides.items():
        if value is ...:
            manifest.pop(key, None)
        else:
            manifest[key] = value
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return directory


_ENV_PY = '''
"""Alembic environment of the test plugin's own chain (own version table)."""
import asyncio

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

VERSION_TABLE = "{env_version_table}"
config = context.config


def _run(connection):
    context.configure(connection=connection, target_metadata=None, version_table=VERSION_TABLE)
    with context.begin_transaction():
        context.run_migrations()


async def _online():
    engine = create_async_engine(config.get_main_option("sqlalchemy.url"), poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run)
            await connection.commit()
    finally:
        await engine.dispose()


asyncio.run(_online())
'''

_REVISION = '''
"""{revision}"""
from alembic import op

revision = "{revision}"
down_revision = {down!r}
branch_labels = None
depends_on = None


def upgrade():
    op.execute("{upgrade_sql}")


def downgrade():
    op.execute("{downgrade_sql}")
'''


def build_chain_package(
    root: Path,
    *,
    package: str,
    plugin_id: str,
    database_url: str,
    version_table: str,
    env_version_table: str | None = None,
    revisions: tuple[str, ...] = ("0001", "0002"),
    fork: bool = False,
    ui_dir: Path | None = None,
    fail_after_register: bool = False,
) -> str:
    """Write an importable plugin package below ``root`` and return its spec.

    The package registers plugin ``plugin_id`` with a permission, optionally a
    UI directory, and a migration chain whose revisions create and extend the
    table ``<plugin_id>_things``. ``env_version_table`` lets the chain's
    ``env.py`` disagree with the registered ``version_table``; ``fork`` gives
    the chain two heads; ``fail_after_register`` makes the entry callable raise
    after it registered.
    """
    pkg = root / package
    versions = pkg / "migrations" / "versions"
    versions.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    table = f"{plugin_id}_things"
    (pkg / "migrations" / "env.py").write_text(
        _ENV_PY.format(env_version_table=env_version_table or version_table)
    )
    (pkg / "migrations" / "script.py.mako").write_text("")
    previous = None
    for index, name in enumerate(revisions):
        revision = f"{plugin_id}_{name}"
        if index == 0:
            up, down = f"CREATE TABLE {table} (id integer PRIMARY KEY)", f"DROP TABLE {table}"
        else:
            up = f"ALTER TABLE {table} ADD COLUMN c{index} integer"
            down = f"ALTER TABLE {table} DROP COLUMN c{index}"
        (versions / f"{revision}.py").write_text(
            _REVISION.format(revision=revision, down=previous, upgrade_sql=up, downgrade_sql=down)
        )
        previous = revision
    if fork:
        (versions / f"{plugin_id}_fork.py").write_text(
            _REVISION.format(
                revision=f"{plugin_id}_fork",
                down=f"{plugin_id}_{revisions[0]}",
                upgrade_sql="SELECT 1",
                downgrade_sql="SELECT 1",
            )
        )
    (pkg / "plugin.py").write_text(
        textwrap.dedent(
            f'''
            from pathlib import Path

            from alembic.config import Config

            from utils.plugin_registry import PluginMigrations, register_plugin

            HERE = Path(__file__).parent


            def alembic_config():
                cfg = Config()
                cfg.set_main_option("script_location", str(HERE / "migrations"))
                cfg.set_main_option("sqlalchemy.url", {database_url!r})
                return cfg


            def register():
                register_plugin(
                    plugin_id={plugin_id!r},
                    version="0.3.0",
                    permissions={{"{plugin_id}.use": "Use the sample extension"}},
                    ui_dir={str(ui_dir)!r} if {ui_dir is not None!r} else None,
                    migrations=PluginMigrations(alembic_config=alembic_config, version_table={version_table!r}),
                )
                if {fail_after_register!r}:
                    raise RuntimeError("the entry callable failed after registering")
            '''
        )
    )
    return f"{package}.plugin:register"
