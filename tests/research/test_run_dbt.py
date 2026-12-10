"""dbt executable discovery for the dbt agent and tool."""

from pathlib import Path

import pytest

from tabulaflow.research.agents import DbtAgent
from tabulaflow.research.tools import RunDbtTool


@pytest.fixture
def no_dbt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tabulaflow.research.tools.run_dbt.shutil.which", lambda *args, **kwargs: None)


@pytest.mark.usefixtures("no_dbt")
def test_dbt_agent_fails_at_construction_without_dbt() -> None:
    with pytest.raises(RuntimeError, match="uv tool install dbt-core --with dbt-duckdb"):
        DbtAgent(DbtAgent.config_cls())


@pytest.mark.usefixtures("no_dbt")
def test_run_dbt_tool_fails_at_construction_without_dbt(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="dbt is not installed"):
        RunDbtTool(str(tmp_path))
