"""The migration chains of the plugins an instance loads (#1742, phase 0b).

    python -m utils.plugin_migrations describe   # no database needed
    python -m utils.plugin_migrations current    # revisions in the database
    python -m utils.plugin_migrations upgrade    # every chain to its head

A plugin with tables brings its own Alembic chain with its own version table
and registers it (``utils.plugin_registry.PluginMigrations``). Plugin revisions
never enter the core chain: they would give it several heads, which the deploy
gate aborts on. This module is what the migration Job, the compose updater and
the deploy gate run AFTER the core chain.

Which plugins: the ones named in ``PLUGIN_MODULE`` / ``PLUGIN_MODULES``, loaded
exactly as the API loads them (``load_plugin_spec``) -- but without an
application: hook handlers get registered and are never run. An instance that
names no plugin, or whose plugins register no chain, gets ``chains=0`` and
nothing else happens.

Output is line-oriented and every line this module means starts with
``RENFIELD_PLUGIN_``; log lines of the plugins or of Alembic may sit between
them and are ignored by the callers (``bin/lib/plugin-migration-gate.sh``).
The closing ``..._OK`` line tells "nothing to report" from "the command died".

    RENFIELD_PLUGIN_LOAD_FAILED spec=<module:callable> error=<text>
    RENFIELD_PLUGIN_UI id=<id> ok=1 api_version=<n> entry=<file>
    RENFIELD_PLUGIN_UI id=<id> ok=0 error=<text>
    RENFIELD_PLUGIN_CHAIN id=<id> table=<version table> heads=<a,b> known=<a,b,c>
    RENFIELD_PLUGIN_CHAIN_FAILED id=<id> error=<text>
    RENFIELD_PLUGIN_DESCRIBE_OK plugins=<n> chains=<n>
"""

from __future__ import annotations

import asyncio
import os
import re
import sys

from utils.log_safety import install_log_sink
from utils.plugin_db_revisions import format_lines, read_revisions
from utils.plugin_registry import (
    RegisteredPlugin,
    configured_plugin_specs,
    load_plugin_spec,
    registered_plugins,
)

_UNSAFE = re.compile(r"[^A-Za-z0-9_.:/'-]+")


def _token(text: object) -> str:
    """One whitespace-free word for a ``key=value`` field."""
    return _UNSAFE.sub("_", str(text)).strip("_")[:200] or "unknown"


def _out(line: str) -> None:
    print(line, flush=True)


async def _load_configured(specs: list[str]) -> list[tuple[str, str]]:
    failures: list[tuple[str, str]] = []
    for spec in specs:
        try:
            await load_plugin_spec(spec)
        except Exception as exc:  # a plugin may fail in any way; report, go on
            failures.append((spec, f"{type(exc).__name__}: {exc}"))
    return failures


def load_plugins(specs: list[str] | None = None) -> list[tuple[str, str]]:
    """Load the configured plugins; returns ``(spec, error)`` for each failure."""
    if specs is None:
        from utils.config import settings

        specs = configured_plugin_specs(settings.plugin_module, settings.plugin_modules)
    return asyncio.run(_load_configured(specs))


def chain_revisions(plugin: RegisteredPlugin) -> tuple[list[str], list[str]]:
    """``(heads, every revision id)`` of a plugin's chain, read from its scripts."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(plugin.migrations.alembic_config())
    heads = sorted(script.get_heads())
    known = sorted(revision.revision for revision in script.walk_revisions())
    return heads, known


def _chains() -> list[RegisteredPlugin]:
    return [plugin for plugin in registered_plugins() if plugin.migrations is not None]


def describe(specs: list[str] | None = None) -> int:
    """What the image holds: load failures, UI bundles, chains. Needs no database."""
    for spec, error in load_plugins(specs):
        _out(f"RENFIELD_PLUGIN_LOAD_FAILED spec={_token(spec)} error={_token(error)}")
    plugins = registered_plugins()
    chains = 0
    for plugin in plugins:
        if plugin.ui is not None:
            _out(
                f"RENFIELD_PLUGIN_UI id={plugin.id} ok=1 "
                f"api_version={plugin.ui.api_version} entry={_token(plugin.ui.entry)}"
            )
        elif plugin.ui_error is not None:
            _out(f"RENFIELD_PLUGIN_UI id={plugin.id} ok=0 error={_token(plugin.ui_error)}")
        if plugin.migrations is None:
            continue
        chains += 1
        try:
            heads, known = chain_revisions(plugin)
        except Exception as exc:
            _out(f"RENFIELD_PLUGIN_CHAIN_FAILED id={plugin.id} error={_token(f'{type(exc).__name__}: {exc}')}")
            continue
        _out(
            f"RENFIELD_PLUGIN_CHAIN id={plugin.id} table={plugin.migrations.version_table} "
            f"heads={','.join(heads)} known={','.join(known)}"
        )
    _out(f"RENFIELD_PLUGIN_DESCRIBE_OK plugins={len(plugins)} chains={chains}")
    return 0


def current(specs: list[str] | None = None, database_url: str | None = None) -> int:
    """The revision each registered chain's version table holds in the database."""
    load_plugins(specs)
    tables = [plugin.migrations.version_table for plugin in _chains()]
    for line in format_lines(asyncio.run(read_revisions(tables, database_url))):
        _out(line)
    return 0


def upgrade(specs: list[str] | None = None, database_url: str | None = None) -> int:
    """Upgrade every registered chain to its head. Non-zero when one did not get there.

    A plugin that fails to LOAD is treated the way the API startup treats it:
    reported and skipped, unless ``PLUGIN_REQUIRED`` is on -- then nothing is
    migrated past it and the command fails.
    """
    from alembic import command
    from utils.config import settings

    failures = load_plugins(specs)
    for spec, error in failures:
        _out(f"RENFIELD_PLUGIN_LOAD_FAILED spec={_token(spec)} error={_token(error)}")
    if failures and settings.plugin_required:
        print("PLUGIN_REQUIRED is set and a plugin failed to load -- no plugin chain was upgraded.", file=sys.stderr)
        return 1

    failed = 0
    chains = _chains()
    for plugin in chains:
        table = plugin.migrations.version_table
        try:
            heads, _known = chain_revisions(plugin)
            command.upgrade(plugin.migrations.alembic_config(), "head")
            stored = sorted(asyncio.run(read_revisions([table], database_url))[table])
        except Exception as exc:
            failed += 1
            _out(f"RENFIELD_PLUGIN_UPGRADE_FAILED id={plugin.id} error={_token(f'{type(exc).__name__}: {exc}')}")
            continue
        if stored != heads:
            # The upgrade ran, yet the declared table does not hold the head:
            # the plugin's env.py writes to another version table than the one
            # it registered. The gate would read "behind" on every deploy.
            failed += 1
            _out(
                f"RENFIELD_PLUGIN_UPGRADE_FAILED id={plugin.id} "
                f"error=version_table_{table}_holds_{_token(','.join(stored) or 'nothing')}_not_{_token(','.join(heads))}"
            )
            continue
        _out(f"RENFIELD_PLUGIN_UPGRADED id={plugin.id} table={table} head={','.join(heads)}")
    if failed:
        return 1
    _out(f"RENFIELD_PLUGIN_UPGRADE_OK chains={len(chains)}")
    return 0


_COMMANDS = {"describe": describe, "current": current, "upgrade": upgrade}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in _COMMANDS:
        print("usage: python -m utils.plugin_migrations {describe|current|upgrade}", file=sys.stderr)
        return 2
    return _COMMANDS[args[0]]()


if __name__ == "__main__":
    # A process of its own that never imports `main.py`: without this, the
    # plugins it loads would log through loguru's built-in sink, which prints
    # the variable values of every frame into a traceback.
    install_log_sink(os.getenv("LOG_LEVEL", "INFO"))
    sys.exit(main())
