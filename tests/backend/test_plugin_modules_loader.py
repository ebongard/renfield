"""Unit tests for the multi-plugin startup loader (``api.lifecycle._load_plugin_module``).

Renfield supports a single startup plugin via ``PLUGIN_MODULE`` and a
comma-separated list via ``PLUGIN_MODULES``. The loader must invoke each
configured ``module:callable`` exactly once, dedupe entries that appear in
both settings, and swallow a failing plugin so it never crashes startup —
unless ``PLUGIN_REQUIRED`` is on, in which case a failing plugin aborts startup
with an error that names the spec.

The import mechanism is monkeypatched so the test is hermetic — no real
plugin modules are needed.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from api import lifecycle

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture
def fake_modules(monkeypatch):
    """Patch ``importlib.import_module`` to resolve named fake modules.

    Returns a dict ``{module_path: SimpleNamespace}`` whose attributes are the
    callables the loader will invoke. Tests register callables onto these.
    """
    registry: dict[str, SimpleNamespace] = {}

    def fake_import(module_path: str):
        if module_path not in registry:
            raise ImportError(f"no fake module {module_path}")
        return registry[module_path]

    import importlib

    monkeypatch.setattr(importlib, "import_module", fake_import)
    return registry


def _set_settings(
    monkeypatch, *, plugin_module: str = "", plugin_modules: str = "", plugin_required: bool = False
):
    monkeypatch.setattr(
        lifecycle.settings, "plugin_required", plugin_required, raising=False
    )
    # The load record is module-global; a spec left over from another test must
    # not decide this one.
    monkeypatch.setattr(lifecycle, "_plugin_status", {})
    monkeypatch.setattr(
        lifecycle.settings, "plugin_module", plugin_module, raising=False
    )
    monkeypatch.setattr(
        lifecycle.settings, "plugin_modules", plugin_modules, raising=False
    )


async def test_plugin_modules_invokes_each_once(fake_modules, monkeypatch):
    reg1, reg2 = MagicMock(), MagicMock()
    fake_modules["a.b"] = SimpleNamespace(reg1=reg1)
    fake_modules["c.d"] = SimpleNamespace(reg2=reg2)

    _set_settings(monkeypatch, plugin_modules="a.b:reg1,c.d:reg2")

    await lifecycle._load_plugin_module()

    reg1.assert_called_once_with()
    reg2.assert_called_once_with()


async def test_plugin_module_singular_still_works(fake_modules, monkeypatch):
    register = MagicMock()
    fake_modules["only.one"] = SimpleNamespace(register=register)

    _set_settings(monkeypatch, plugin_module="only.one:register")

    await lifecycle._load_plugin_module()

    register.assert_called_once_with()


async def test_both_set_dedupes(fake_modules, monkeypatch):
    shared = MagicMock()
    extra = MagicMock()
    fake_modules["dup.mod"] = SimpleNamespace(reg=shared)
    fake_modules["other.mod"] = SimpleNamespace(init=extra)

    # Same spec in both singular and the list — must run once.
    _set_settings(
        monkeypatch,
        plugin_module="dup.mod:reg",
        plugin_modules="dup.mod:reg,other.mod:init",
    )

    await lifecycle._load_plugin_module()

    shared.assert_called_once_with()
    extra.assert_called_once_with()


async def test_failing_plugin_does_not_crash_and_others_load(fake_modules, monkeypatch):
    good = MagicMock()
    boom = MagicMock(side_effect=RuntimeError("kaboom"))
    fake_modules["good.mod"] = SimpleNamespace(reg=good)
    fake_modules["bad.mod"] = SimpleNamespace(reg=boom)
    # "missing.mod" is intentionally NOT registered → ImportError.

    _set_settings(
        monkeypatch,
        plugin_modules="bad.mod:reg,missing.mod:reg,good.mod:reg",
    )

    # Must not raise despite a raising callable and an unimportable module.
    await lifecycle._load_plugin_module()

    boom.assert_called_once_with()
    good.assert_called_once_with()


async def test_async_register_callable_is_awaited(fake_modules, monkeypatch):
    from unittest.mock import AsyncMock

    areg = AsyncMock()
    fake_modules["async.mod"] = SimpleNamespace(register=areg)

    _set_settings(monkeypatch, plugin_modules="async.mod:register")

    await lifecycle._load_plugin_module()

    areg.assert_awaited_once_with()


async def test_empty_settings_is_noop(fake_modules, monkeypatch):
    _set_settings(monkeypatch, plugin_module="", plugin_modules="")
    # No modules registered; should simply do nothing without error.
    await lifecycle._load_plugin_module()


async def test_plugin_required_defaults_to_off():
    from utils.config import Settings

    assert Settings.model_fields["plugin_required"].default is False


async def test_required_failing_plugin_aborts_startup_and_names_the_spec(fake_modules, monkeypatch):
    good = MagicMock()
    boom = MagicMock(side_effect=RuntimeError("kaboom"))
    fake_modules["good.mod"] = SimpleNamespace(reg=good)
    fake_modules["bad.mod"] = SimpleNamespace(reg=boom)
    # "missing.mod" is intentionally NOT registered → ImportError.

    _set_settings(
        monkeypatch,
        plugin_modules="bad.mod:reg,missing.mod:reg,good.mod:reg",
        plugin_required=True,
    )

    with pytest.raises(lifecycle.PluginLoadError) as excinfo:
        await lifecycle._load_plugin_module()

    message = str(excinfo.value)
    assert "bad.mod:reg" in message
    assert "missing.mod:reg" in message
    assert "RuntimeError" in message
    # The healthy plugin is not blamed, and it was still attempted: every spec
    # is tried before the abort, so the log names all failures at once.
    assert "good.mod:reg" not in message
    good.assert_called_once_with()


async def test_required_with_all_plugins_loading_does_not_raise(fake_modules, monkeypatch):
    """Negative control: the flag alone aborts nothing."""
    good = MagicMock()
    fake_modules["good.mod"] = SimpleNamespace(reg=good)

    _set_settings(monkeypatch, plugin_modules="good.mod:reg", plugin_required=True)

    await lifecycle._load_plugin_module()

    good.assert_called_once_with()
    assert lifecycle.failed_plugins() == []


async def test_required_without_any_plugin_configured_does_not_raise(fake_modules, monkeypatch):
    _set_settings(monkeypatch, plugin_required=True)

    await lifecycle._load_plugin_module()


async def test_required_ignores_a_stale_failure_of_an_unconfigured_spec(fake_modules, monkeypatch):
    """Only the specs configured now decide; an old record does not."""
    good = MagicMock()
    fake_modules["good.mod"] = SimpleNamespace(reg=good)
    _set_settings(monkeypatch, plugin_modules="good.mod:reg", plugin_required=True)
    lifecycle._plugin_status["gone.mod:reg"] = {"ok": False, "error": "ImportError: gone"}

    await lifecycle._load_plugin_module()

    good.assert_called_once_with()


async def test_failure_without_the_flag_is_recorded_not_raised(fake_modules, monkeypatch):
    """Flag off: the failure is visible in the record, and startup goes on."""
    _set_settings(monkeypatch, plugin_modules="missing.mod:reg")

    await lifecycle._load_plugin_module()

    assert lifecycle.failed_plugins() == ["missing.mod:reg"]


async def test_required_failing_async_register_aborts_startup(fake_modules, monkeypatch):
    async def boom():
        raise RuntimeError("kaboom")

    fake_modules["bad.mod"] = SimpleNamespace(reg=boom)
    _set_settings(monkeypatch, plugin_modules="bad.mod:reg", plugin_required=True)

    with pytest.raises(lifecycle.PluginLoadError, match=r"bad\.mod:reg"):
        await lifecycle._load_plugin_module()


def _load_is_awaited_outside_try(source: str) -> bool:
    """True when ``lifespan`` awaits ``_load_plugin_module()`` and no ``try``
    encloses that call. Judged on the AST, so prose naming it does not count —
    and a ``try/except`` wrapped around the call, which would swallow the abort
    with every loader test still green, fails here."""
    import ast

    tree = ast.parse(source)
    fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan"
    )

    def is_load_call(node) -> bool:
        return (
            isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "_load_plugin_module"
        )

    awaited = [n for n in ast.walk(fn) if is_load_call(n)]
    guarded = [
        n for t in ast.walk(fn) if isinstance(t, ast.Try)
        for n in ast.walk(t) if is_load_call(n)
    ]
    return bool(awaited) and not guarded


async def test_lifespan_lets_the_plugin_abort_through():
    import inspect

    assert _load_is_awaited_outside_try(inspect.getsource(lifecycle))


async def test_negative_control_a_guarded_or_missing_call_is_detected():
    guarded = (
        "async def lifespan(app):\n"
        "    try:\n"
        "        await _load_plugin_module()\n"
        "    except Exception:\n"
        "        pass\n"
    )
    prose_only = (
        "async def lifespan(app):\n"
        '    """await _load_plugin_module() happens here."""\n'
        "    # await _load_plugin_module()\n"
    )
    plain = "async def lifespan(app):\n    await _load_plugin_module()\n"

    assert not _load_is_awaited_outside_try(guarded)
    assert not _load_is_awaited_outside_try(prose_only)
    assert _load_is_awaited_outside_try(plain)

