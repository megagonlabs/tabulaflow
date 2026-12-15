import pandas as pd

from tabulaflow.agents.chat import ChatSession
from tabulaflow.core import ExecResult
from tabulaflow.data.registry import DataConnectorRegistry
from tabulaflow.output.store import OutputStore


async def test_standalone_session_creates_its_own_output_store() -> None:
    registry = DataConnectorRegistry()
    async with ChatSession(registry, model="test", reasoning="low") as agent:
        assert isinstance(agent.output_store, OutputStore)


async def test_output_store_survives_agent_replacement() -> None:
    registry = DataConnectorRegistry()
    store = OutputStore()
    source = await store.add_fixed_artifact_source(
        "workspace", "duckdb", "SELECT 1 AS x", ExecResult(df=pd.DataFrame({"x": [1]}))
    )
    async with ChatSession(registry, model="test", reasoning="low", output_store=store) as agent:
        result = await agent._tools.render_chart(
            source.id, vegalite_spec='{"mark":"bar","encoding":{"x":{"field":"x","type":"quantitative"}}}'
        )
        assert "CHART1" in result

    chart = store.get_artifact("CHART1")
    async with ChatSession(registry, model="test", reasoning="low", output_store=store) as replacement:
        assert replacement.output_store.get_artifact("CHART1") == chart
