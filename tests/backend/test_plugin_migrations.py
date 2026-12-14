"""Plugin migration chains (#1742, phase 0b): the registry-driven CLI the
migration Job, the compose updater and the deploy gate run after the core
chain, and the probe that reads a version table from the live database.

Real Postgres and a real Alembic chain: a throwaway plugin package is written
to disk, loaded the way the backend loads plugins, upgraded, and read back.
The shell half of the gate (what it does with these lines) is covered in
test_deploy_migration_gate.py and test_update_compose_instance.py.
"""

from __future__ import annotations

import itertools
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text

from tests.backend.plugin_ui_kit import ENTRY_FILE, build_chain_package, build_ui
from utils import plugin_db_revisions, plugin_migrations
from utils import plugin_registry as registry
from utils.config import settings

pytestmark = [pytest.mark.database, pytest.mark.postgres]

_PACKAGE_NUMBERS = itertools.count()
_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
_PLUGIN_TABLES = (
    "sample_things", "alembic_version_sample", "alembic_version_elsewhere",
    "forked_things", "alembic_version_forked", "second_things", "alembic_version_second",
)


@pytest.fixture(autouse=True)
def _empty_registry():
    registry.clear_registry()
    yield
    registry.clear_registry()


@pytest.fixture
async def clean_db(async_engine, pg_url):
    """The run's database without any table a plugin chain of these tests makes."""

    async def _drop():
        async with async_engine.begin() as conn:
            for table in _PLUGIN_TABLES:
                await conn.execute(text(f'DROP TABLE IF EXISTS "{table}"'))

    await _drop()
    yield pg_url
    await _drop()


@pytest.fixture
def plugin_package(tmp_path, monkeypatch, clean_db):
    """Factory for an importable plugin package with its own chain."""
    monkeypatch.syspath_prepend(str(tmp_path))
    built: list[str] = []

    def _build(**kwargs):
        kwargs.setdefault("plugin_id", "sample")
        kwargs.setdefault("version_table", f"alembic_version_{kwargs['plugin_id']}")
        # A name no earlier test used: an imported package stays in
        # sys.modules, and the next test's package lives in another directory.
        package = f"plugin_pkg_{next(_PACKAGE_NUMBERS)}"
        built.append(package)
        return build_chain_package(tmp_path, package=package, database_url=clean_db, **kwargs)

    yield _build
    for name in [m for m in sys.modules if m.split(".")[0] in built]:
        del sys.modules[name]


def _lines(capsys) -> list[str]:
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith("RENFIELD_PLUGIN_")]


async def _table_exists(engine, table: str) -> bool:
    async with engine.connect() as conn:
        return (await conn.execute(text("SELECT to_regclass(:n)"), {"n": table})).scalar() is not None


# The CLI functions call asyncio.run() themselves (they are a command line), so
# these tests are synchronous and reach the database through helpers.
def _run(coro):
    import asyncio

    return asyncio.run(coro)


def _revisions(url: str, *tables: str) -> dict[str, list[str]]:
    return _run(plugin_db_revisions.read_revisions(list(tables), url))


def _exec(url: str, statement: str) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    async def _go():
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.begin() as conn:
                await conn.execute(text(statement))
        finally:
            await engine.dispose()

    _run(_go())


# ---- describe: what the image holds ----------------------------------------


def test_describe_reports_the_chain_without_touching_the_database(plugin_package, clean_db, capsys):
    spec = plugin_package()
    assert plugin_migrations.describe([spec]) == 0
    assert _lines(capsys) == [
        "RENFIELD_PLUGIN_CHAIN id=sample table=alembic_version_sample "
        "heads=sample_0002 known=sample_0001,sample_0002",
        "RENFIELD_PLUGIN_DESCRIBE_OK plugins=1 chains=1",
    ]
    # Nothing was applied: describe reads the scripts only.
    assert _revisions(clean_db, "alembic_version_sample") == {"alembic_version_sample": []}


def test_describe_without_any_plugin_reports_zero(capsys):
    """An instance that names no plugin: one closing line, nothing else."""
    assert plugin_migrations.describe([]) == 0
    assert _lines(capsys) == ["RENFIELD_PLUGIN_DESCRIBE_OK plugins=0 chains=0"]


def test_describe_reads_the_configured_specs_from_the_settings(plugin_package, monkeypatch, capsys):
    monkeypatch.setattr(settings, "plugin_module", "")
    monkeypatch.setattr(settings, "plugin_modules", plugin_package())
    assert plugin_migrations.describe() == 0
    assert _lines(capsys)[-1] == "RENFIELD_PLUGIN_DESCRIBE_OK plugins=1 chains=1"


def test_describe_names_a_plugin_that_does_not_load(plugin_package, capsys):
    """Both kinds: a module that does not exist and an entry callable that
    raises after registering -- neither leaves a chain behind."""
    broken = plugin_package(fail_after_register=True)
    assert plugin_migrations.describe(["no_such_plugin_pkg.plugin:register", broken]) == 0
    lines = _lines(capsys)
    assert lines[0].startswith("RENFIELD_PLUGIN_LOAD_FAILED spec=no_such_plugin_pkg.plugin:register error=ModuleNotFoundError")
    assert lines[1].startswith(f"RENFIELD_PLUGIN_LOAD_FAILED spec={broken} error=RuntimeError")
    assert lines[2] == "RENFIELD_PLUGIN_DESCRIBE_OK plugins=0 chains=0"


def test_describe_reports_a_forked_chain_and_the_ui_bundle(plugin_package, tmp_path, capsys):
    forked = plugin_package(plugin_id="forked", fork=True)
    with_ui = plugin_package(plugin_id="sample", ui_dir=build_ui(tmp_path / "ui"))
    without_bundle = plugin_package(plugin_id="second", ui_dir=tmp_path / "not-built")
    assert plugin_migrations.describe([forked, with_ui, without_bundle]) == 0
    lines = _lines(capsys)
    assert (
        "RENFIELD_PLUGIN_CHAIN id=forked table=alembic_version_forked "
        "heads=forked_0002,forked_fork known=forked_0001,forked_0002,forked_fork"
    ) in lines
    assert f"RENFIELD_PLUGIN_UI id=sample ok=1 api_version=1 entry={ENTRY_FILE}" in lines
    assert any(line.startswith("RENFIELD_PLUGIN_UI id=second ok=0 error=UI_directory_does_not_exist") for line in lines)
    assert lines[-1] == "RENFIELD_PLUGIN_DESCRIBE_OK plugins=3 chains=3"


def test_describe_reports_a_chain_whose_scripts_cannot_be_read(monkeypatch, capsys):
    import types

    from utils.plugin_registry import PluginMigrations, register_plugin

    def boom():
        raise FileNotFoundError("no script directory")

    module = types.SimpleNamespace(
        register=lambda: register_plugin(
            plugin_id="sample", version="1",
            migrations=PluginMigrations(alembic_config=boom, version_table="alembic_version_sample"),
        )
    )
    monkeypatch.setitem(sys.modules, "fake_unreadable_chain", module)
    assert plugin_migrations.describe(["fake_unreadable_chain:register"]) == 0
    lines = _lines(capsys)
    assert lines[0].startswith("RENFIELD_PLUGIN_CHAIN_FAILED id=sample error=FileNotFoundError")
    assert lines[-1] == "RENFIELD_PLUGIN_DESCRIBE_OK plugins=1 chains=1"


# ---- upgrade + current ------------------------------------------------------


def test_upgrade_applies_the_chain_and_current_reports_it(plugin_package, clean_db, capsys):
    spec = plugin_package()
    assert plugin_migrations.current([spec], clean_db) == 0
    assert _lines(capsys) == [
        "RENFIELD_PLUGIN_DB table=alembic_version_sample revs=",
        "RENFIELD_PLUGIN_DB_OK tables=1",
    ]

    registry.clear_registry()
    assert plugin_migrations.upgrade([spec], clean_db) == 0
    assert _lines(capsys) == [
        "RENFIELD_PLUGIN_UPGRADED id=sample table=alembic_version_sample head=sample_0002",
        "RENFIELD_PLUGIN_UPGRADE_OK chains=1",
    ]
    # The plugin's table exists with the column of the second revision, and
    # the core's version table was not touched by the plugin chain.
    _exec(clean_db, "INSERT INTO sample_things (id, c1) VALUES (1, 2)")
    assert _revisions(clean_db, "alembic_version_sample") == {"alembic_version_sample": ["sample_0002"]}

    registry.clear_registry()
    assert plugin_migrations.current([spec], clean_db) == 0
    assert _lines(capsys)[0] == "RENFIELD_PLUGIN_DB table=alembic_version_sample revs=sample_0002"

    # Idempotent: a second run is a no-op and still succeeds.
    registry.clear_registry()
    assert plugin_migrations.upgrade([spec], clean_db) == 0


def test_upgrade_continues_from_a_database_that_is_behind(plugin_package, clean_db, capsys):
    """The gate's "behind" case made real: only the first revision applied."""
    old = plugin_package(revisions=("0001",))
    assert plugin_migrations.upgrade([old], clean_db) == 0
    assert _revisions(clean_db, "alembic_version_sample")["alembic_version_sample"] == ["sample_0001"]

    registry.clear_registry()
    new = plugin_package()
    assert plugin_migrations.describe([new]) == 0
    assert "heads=sample_0002 known=sample_0001,sample_0002" in _lines(capsys)[-2]
    registry.clear_registry()
    assert plugin_migrations.upgrade([new], clean_db) == 0
    assert _revisions(clean_db, "alembic_version_sample")["alembic_version_sample"] == ["sample_0002"]


def test_upgrade_without_any_plugin_does_nothing(clean_db, capsys):
    assert plugin_migrations.upgrade([], clean_db) == 0
    assert _lines(capsys) == ["RENFIELD_PLUGIN_UPGRADE_OK chains=0"]
    assert plugin_migrations.current([], clean_db) == 0
    assert _lines(capsys) == ["RENFIELD_PLUGIN_DB_OK tables=0"]


def test_a_version_table_that_disagrees_with_env_py_fails_loudly(plugin_package, clean_db, capsys):
    """The plugin registered one table, its env.py writes another. The upgrade
    ran -- and still must not count as done, or the gate reads "behind" on
    every deploy from then on."""
    spec = plugin_package(version_table="alembic_version_sample", env_version_table="alembic_version_elsewhere")
    assert plugin_migrations.upgrade([spec], clean_db) == 1
    lines = _lines(capsys)
    assert lines == [
        "RENFIELD_PLUGIN_UPGRADE_FAILED id=sample "
        "error=version_table_alembic_version_sample_holds_nothing_not_sample_0002"
    ]


def test_a_forked_chain_fails_the_upgrade_and_other_chains_still_run(plugin_package, clean_db, capsys):
    forked = plugin_package(plugin_id="forked", fork=True)
    fine = plugin_package(plugin_id="second")
    assert plugin_migrations.upgrade([forked, fine], clean_db) == 1
    lines = _lines(capsys)
    assert lines[0].startswith("RENFIELD_PLUGIN_UPGRADE_FAILED id=forked error=CommandError")
    assert lines[1] == "RENFIELD_PLUGIN_UPGRADED id=second table=alembic_version_second head=second_0002"
    assert not any(line.startswith("RENFIELD_PLUGIN_UPGRADE_OK") for line in lines)


@pytest.mark.parametrize(("required", "expected"), [(False, 0), (True, 1)])
def test_a_plugin_that_does_not_load_follows_plugin_required(
    plugin_package, clean_db, monkeypatch, capsys, required, expected
):
    """As the API startup: skipped by default, fatal with PLUGIN_REQUIRED."""
    monkeypatch.setattr(settings, "plugin_required", required)
    fine = plugin_package()
    assert plugin_migrations.upgrade(["no_such_plugin_pkg.plugin:register", fine], clean_db) == expected
    applied = _revisions(clean_db, "alembic_version_sample")["alembic_version_sample"]
    assert applied == ([] if required else ["sample_0002"])
    assert _lines(capsys)[0].startswith("RENFIELD_PLUGIN_LOAD_FAILED spec=no_such_plugin_pkg.plugin:register")


def test_the_command_line_knows_three_commands(monkeypatch, capsys):
    assert plugin_migrations.main([]) == 2
    assert plugin_migrations.main(["downgrade"]) == 2
    assert "usage" in capsys.readouterr().err
    assert plugin_migrations.main(["describe", "extra"]) == 2
    # Control: a known command runs (an instance that names no plugin).
    monkeypatch.setattr(settings, "plugin_module", "")
    monkeypatch.setattr(settings, "plugin_modules", "")
    assert plugin_migrations.main(["describe"]) == 0
    assert _lines(capsys) == ["RENFIELD_PLUGIN_DESCRIBE_OK plugins=0 chains=0"]


def test_a_plugin_without_a_chain_is_counted_but_has_none(monkeypatch, capsys):
    """What every plugin of today looks like to the gate: it loads, it may
    register a permission, it brings no chain."""
    import types

    from utils.plugin_registry import register_plugin

    module = types.SimpleNamespace(
        register=lambda: register_plugin(plugin_id="sample", version="1", permissions=["sample.use"])
    )
    monkeypatch.setitem(sys.modules, "fake_chainless_plugin", module)
    assert plugin_migrations.describe(["fake_chainless_plugin:register"]) == 0
    assert _lines(capsys) == ["RENFIELD_PLUGIN_DESCRIBE_OK plugins=1 chains=0"]


def test_the_probe_command_reads_the_instance_database_from_the_settings(clean_db, monkeypatch, capsys):
    """Without an explicit URL -- as in the pod -- the probe asks the settings;
    a synchronous ``postgresql://`` URL is read with the async driver."""
    _exec(clean_db, "CREATE TABLE alembic_version_sample (version_num varchar(32) PRIMARY KEY)")
    _exec(clean_db, "INSERT INTO alembic_version_sample VALUES ('sample_0001')")
    monkeypatch.setattr(settings, "database_url", clean_db.replace("postgresql+asyncpg://", "postgresql://", 1))
    assert plugin_db_revisions.main(["alembic_version_sample", "alembic_version_sample"]) == 0
    assert _lines(capsys) == [
        "RENFIELD_PLUGIN_DB table=alembic_version_sample revs=sample_0001",
        "RENFIELD_PLUGIN_DB_OK tables=1",
    ]


# ---- the probe the deploy gate pipes into the old pod ------------------------


def test_the_probe_reads_absent_empty_single_and_forked_tables(clean_db):
    _exec(clean_db, "CREATE TABLE alembic_version_sample (version_num varchar(32) PRIMARY KEY)")
    _exec(clean_db, "CREATE TABLE alembic_version_forked (version_num varchar(32) PRIMARY KEY)")
    _exec(clean_db, "INSERT INTO alembic_version_forked VALUES ('b_head'), ('a_head')")
    _exec(clean_db, "CREATE TABLE alembic_version_second (version_num varchar(32) PRIMARY KEY)")
    _exec(clean_db, "INSERT INTO alembic_version_second VALUES ('second_0001')")
    found = _revisions(
        clean_db, "alembic_version_elsewhere", "alembic_version_sample",
        "alembic_version_forked", "alembic_version_second",
    )
    assert found == {
        "alembic_version_elsewhere": [],          # no such table: never applied
        "alembic_version_sample": [],             # table without a row
        "alembic_version_forked": ["a_head", "b_head"],
        "alembic_version_second": ["second_0001"],
    }
    assert plugin_db_revisions.format_lines(found) == [
        "RENFIELD_PLUGIN_DB table=alembic_version_elsewhere revs=",
        "RENFIELD_PLUGIN_DB table=alembic_version_sample revs=",
        "RENFIELD_PLUGIN_DB table=alembic_version_forked revs=a_head,b_head",
        "RENFIELD_PLUGIN_DB table=alembic_version_second revs=second_0001",
        "RENFIELD_PLUGIN_DB_OK tables=4",
    ]


@pytest.mark.parametrize("table", ['x"; DROP TABLE users; --', "Users", "a b", "public.users", ""])
def test_the_probe_refuses_anything_but_a_plain_identifier(clean_db, table):
    with pytest.raises(plugin_db_revisions.InvalidTableName):
        _revisions(clean_db, table)
    assert plugin_db_revisions.main([table]) == 2
    # Control: the same call with a plain name answers.
    assert _revisions(clean_db, "alembic_version_sample") == {"alembic_version_sample": []}


def test_the_probe_runs_from_stdin_with_nothing_but_the_backend_on_the_path(clean_db, tmp_path):
    """Exactly how bin/deploy-production.sh uses it: the FILE is piped into
    ``python - <tables>`` in a pod that may not have it on disk. The working
    directory holds only a stand-in ``utils.config`` -- if the probe imported
    anything else of the project, this would fail."""
    _exec(clean_db, "CREATE TABLE alembic_version_sample (version_num varchar(32) PRIMARY KEY)")
    _exec(clean_db, "INSERT INTO alembic_version_sample VALUES ('sample_0002')")
    (tmp_path / "utils").mkdir()
    (tmp_path / "utils" / "__init__.py").write_text("")
    (tmp_path / "utils" / "config.py").write_text(
        f"class _S:\n    database_url = {clean_db!r}\n\n\nsettings = _S()\n"
    )
    script = (_BACKEND / "utils" / "plugin_db_revisions.py").read_text()
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = subprocess.run(
        [sys.executable, "-", "alembic_version_sample", "alembic_version_elsewhere"],
        input=script, capture_output=True, text=True, cwd=tmp_path, env=env, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == [
        "RENFIELD_PLUGIN_DB table=alembic_version_sample revs=sample_0002",
        "RENFIELD_PLUGIN_DB table=alembic_version_elsewhere revs=",
        "RENFIELD_PLUGIN_DB_OK tables=2",
    ]
