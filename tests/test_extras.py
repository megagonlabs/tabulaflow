"""Optional-dependency extras: package metadata consistency and install hints."""

import importlib
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

from tabulaflow._extras import require_extra

ROOT = Path(__file__).resolve().parents[1]


def _pyproject(path: Path) -> dict[str, Any]:
    with path.open("rb") as file:
        return tomllib.load(file)


SLIM = _pyproject(ROOT / "pyproject.toml")["project"]
FULL = _pyproject(ROOT / "packages" / "tabulaflow" / "pyproject.toml")["project"]
SLIM_REQUIREMENT = re.compile(r"tabulaflow-slim\[(?P<extras>[^\]]+)\]==(?P<version>\S+)")


def test_full_package_pins_the_slim_version() -> None:
    match = SLIM_REQUIREMENT.fullmatch(FULL["dependencies"][0])

    assert match is not None
    assert FULL["version"] == SLIM["version"] == match["version"]


def test_full_package_installs_every_extra() -> None:
    match = SLIM_REQUIREMENT.fullmatch(FULL["dependencies"][0])
    assert match is not None

    assert set(match["extras"].split(",")) == set(SLIM["optional-dependencies"])


def test_require_extra_names_the_extra_to_install() -> None:
    with pytest.raises(ImportError, match=r'pip install "tabulaflow-slim\[research\]"'):
        require_extra("research", "tabulaflow", "tabulaflow_missing_module")


def test_require_extra_accepts_installed_modules() -> None:
    require_extra("research", "tabulaflow", "pydantic.fields")


def test_neo4j_connector_without_driver_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "neo4j", None)
    monkeypatch.delitem(sys.modules, "tabulaflow.data.neo4j", raising=False)

    with pytest.raises(ImportError, match=r"tabulaflow-slim\[neo4j\]"):
        importlib.import_module("tabulaflow.data.neo4j")


@pytest.mark.parametrize(
    "url,module,extra",
    [
        ("postgresql+asyncpg://user@localhost/db", "asyncpg", "postgres"),
        ("mysql+asyncmy://user@localhost/db", "asyncmy", "mysql"),
        ("snowflake://user@account/db", "snowflake", "snowflake"),
    ],
)
async def test_sql_connector_without_driver_names_the_extra(
    monkeypatch: pytest.MonkeyPatch, url: str, module: str, extra: str
) -> None:
    from tabulaflow.data import SQLConnector

    monkeypatch.setitem(sys.modules, module, None)

    with pytest.raises(ImportError, match=rf"tabulaflow-slim\[{extra}\]"):
        await SQLConnector.from_url_async(url)


async def test_sql_connector_with_unknown_driver_keeps_generic_error() -> None:
    from tabulaflow.data import SQLConnector

    with pytest.raises(RuntimeError, match="cannot load a driver"):
        await SQLConnector.from_url_async("postgresql+tabulaflowmissing://user@localhost/db")


async def test_huggingface_fallback_without_datasets_names_the_package(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tabulaflow.data.loaders import huggingface

    monkeypatch.setattr(huggingface, "find_spec", lambda name: None)

    with pytest.raises(ImportError, match="pip install datasets"):
        await huggingface._load_hf_via_datasets_lib("owner/name", None, None, str(tmp_path))
