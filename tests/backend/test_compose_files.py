"""Consistency checks over the Docker Compose files at the repo root.

Two defects are pinned here (#1732, #1734):

* a second service that shares a ``container_name`` with another one cannot
  start next to it, and a GPU variant written as such a service was never
  reachable by the services that depend on ``backend``;
* a compose file that declares ``file: ./secrets/<name>`` for a name
  ``bin/generate-secrets.sh`` does not create fails on a fresh install.

The module skips when the compose files are missing from the test copy; the
copy command in CLAUDE.md includes them.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
BASE_FILES = ["docker-compose.yml", "docker-compose.prod.yml"]
ALL_FILES = [*BASE_FILES, "docker-compose.prod-cpu.yml"]
GPU_OVERRIDE = "docker-compose.gpu.yml"

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(
        not (ROOT / "docker-compose.yml").is_file(),
        reason="compose files are not part of this test copy",
    ),
]


def _load(name: str) -> dict:
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))


def duplicate_container_names(compose: dict) -> set[str]:
    names = [
        service["container_name"]
        for service in compose.get("services", {}).values()
        if "container_name" in service
    ]
    return {name for name in names if names.count(name) > 1}


def secrets_not_created(compose: dict, script: str) -> set[str]:
    created = set(
        re.findall(
            r'^\s*(?:generate_secret|generate_token|prompt_secret)\s+"([a-z0-9_]+)"',
            script,
            re.MULTILINE,
        )
    )
    return set(compose.get("secrets", {})) - created


@pytest.mark.parametrize("name", ALL_FILES)
def test_container_names_are_unique(name):
    assert duplicate_container_names(_load(name)) == set()


def test_duplicate_container_name_is_detected():
    compose = {
        "services": {
            "backend": {"container_name": "renfield-backend"},
            "backend-gpu": {"container_name": "renfield-backend"},
        }
    }
    assert duplicate_container_names(compose) == {"renfield-backend"}


@pytest.mark.parametrize("base", BASE_FILES)
def test_gpu_override_changes_only_the_existing_backend(base):
    override = _load(GPU_OVERRIDE)["services"]
    services = _load(base)["services"]

    assert set(override) <= set(services)
    # Only the Dockerfile is swapped: the build context comes from the base
    # file, and a container name or port here would be a second definition.
    assert set(override["backend"]["build"]) == {"dockerfile"}
    assert "context" in services["backend"]["build"]
    assert "container_name" not in override["backend"]
    assert "ports" not in override["backend"]
    # The GPU image alone leaves Whisper on the CPU (the setting defaults to it).
    assert override["backend"]["environment"]["WHISPER_DEVICE"] == "cuda"


@pytest.mark.parametrize("name", ALL_FILES)
def test_every_declared_secret_is_created_by_the_script(name):
    script = (ROOT / "bin" / "generate-secrets.sh").read_text(encoding="utf-8")
    assert secrets_not_created(_load(name), script) == set()


def test_secret_without_a_script_line_is_detected():
    compose = {"secrets": {"secret_key": {}, "openweather_api_key": {}}}
    script = 'generate_secret "secret_key"\n'
    assert secrets_not_created(compose, script) == {"openweather_api_key"}


@pytest.mark.parametrize("name", ALL_FILES)
def test_postgres_password_secret_is_wired_end_to_end(name):
    compose = _load(name)
    if "postgres_password" not in compose.get("secrets", {}):
        return
    pg = compose["services"]["postgres"]
    be = compose["services"]["backend"]
    assert pg["environment"].get("POSTGRES_PASSWORD_FILE") == "/run/secrets/postgres_password"
    assert "POSTGRES_PASSWORD" not in pg["environment"]
    assert "postgres_password" in pg.get("secrets", [])
    assert "postgres_password" in be.get("secrets", [])
    assert "DATABASE_URL" not in be.get("environment", {})
