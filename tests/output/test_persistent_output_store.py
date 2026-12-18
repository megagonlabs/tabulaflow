import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys

import pandas as pd
import pytest

from tabulaflow.core import ExecResult, GraphResult
from tabulaflow.core.results import GraphResultNode
from tabulaflow.data.registry import DataConnectorRegistry
from tabulaflow.output.resolver import OutputResolver, ResolvedTableArtifact, UnavailableArtifact
from tabulaflow.output.specs import NumberParameter, OutputSpec, TableArtifactSpec
from tabulaflow.output.store import OutputStore


def test_catalog_lifecycle(tmp_path: Path) -> None:
    path = tmp_path / "a # store"
    with pytest.raises(FileNotFoundError):
        OutputStore.open(path)
    assert not path.exists()
    with OutputStore.create(str(path)):
        with pytest.raises(FileExistsError):
            OutputStore.create(path)
    with OutputStore.open(str(path)):
        pass
    with closing(sqlite3.connect(path / "catalog.sqlite")) as db:
        db.execute("PRAGMA user_version = 999")
    with pytest.raises(ValueError, match="version 999"):
        OutputStore.open(path)


def test_parameter_conflict_rolls_back_entire_registration(tmp_path: Path) -> None:
    path = tmp_path / "analysis"
    n = NumberParameter(id="n", label="N", min=1, max=3, step=1, default=1)
    m = n.model_copy(update={"id": "m"})
    with OutputStore.create(path) as store:
        store.add_parameterized_artifact_source("db", [n], "SELECT {{ n }}")
        with pytest.raises(ValueError, match="different definition"):
            store.add_parameterized_artifact_source("db", [m, n.model_copy(update={"default": 2})], "SELECT 1")
    with OutputStore.open(path) as store:
        with pytest.raises(KeyError):
            store.get_artifact_source("S2")
        replacement = m.model_copy(update={"default": 3})
        source = store.add_parameterized_artifact_source("db", [replacement, n], "SELECT {{ m }} + {{ n }}")
        assert store.artifact_source_parameters(source.id) == [replacement, n]


async def test_reopen_after_abrupt_process_exit(tmp_path: Path) -> None:
    path = tmp_path / "analysis"
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import asyncio, os, sys
import pandas as pd
from tabulaflow.core import ExecResult
from tabulaflow.output.store import OutputStore
store = OutputStore.create(sys.argv[1])
source = asyncio.run(store.add_fixed_artifact_source('sales', 'duckdb', 'SELECT 42 AS n',
    ExecResult(df=pd.DataFrame({'n': [42]}))))
store.add_chart_artifact(source.id, {'mark': 'bar'})
os._exit(0)
""",
            str(path),
        ],
        check=True,
    )
    with OutputStore.open(path) as store:
        assert store._results.in_memory_count == 0
        chart = store.get_artifact("CHART1")
        assert store._results.in_memory_count == 0
        result = await OutputResolver(store).resolve_artifact_source("S1")
        assert result.metadata.query == "SELECT 42 AS n"
        pd.testing.assert_frame_equal(result.df, pd.DataFrame({"n": [42]}))
        new = await store.add_fixed_artifact_source("sales", "duckdb", "DELETE FROM t", ExecResult(affected_rows=3))
        assert (new.id, new.result_id) == ("S2", "R2")
        assert store.add_chart_artifact("S1", {"mark": "point"}).id == "CHART2"
    with OutputStore.open(path) as store:
        assert store.get_artifact("CHART1") == chart
        result = await store.get_result("R2")
        assert result.metadata.affected_rows == 3 and result.df is None


async def test_artifacts_and_native_graph_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "analysis"
    graph = GraphResult(nodes=[GraphResultNode(id="a", properties={"name": "Alice"})], edges=[])
    df = pd.DataFrame({"lat": [1.0], "lng": [2.0], "media": [b"image"]})
    with OutputStore.create(path) as store:
        source = await store.add_fixed_artifact_source(
            "db", "cypher", "MATCH (n) RETURN n", ExecResult(df=df, graph=graph)
        )
        points = store.add_map_artifact(
            [source.id], {"layers": [{"type": "points", "source_id": source.id, "lat": "lat", "lng": "lng"}]}
        )
        network = store.add_graph_artifact([], {"nodes": [{"data": [{"id": "a"}], "id": "id"}], "edges": []})
    with OutputStore.open(path) as store:
        assert store.get_artifact(points.id) == points
        assert store.get_artifact(network.id) == network
        result = await store.get_result(source.result_id)
        assert result.graph == graph
        pd.testing.assert_frame_equal(result.df, df)


def test_output_rejects_incompatible_parameter_definitions(tmp_path: Path) -> None:
    with OutputStore.create(tmp_path / "analysis") as store:
        n = NumberParameter(id="n", label="N", min=1, max=3, step=1, default=1)
        source = store.add_parameterized_artifact_source("db", [n], "SELECT {{ n }}")
        output = OutputSpec(
            parameters=[n.model_copy(update={"max": 4.0})],
            sources=[source],
            artifacts=[TableArtifactSpec(id="table", source_id=source.id)],
        )
        with pytest.raises(ValueError, match="Parameter 'n' does not match"):
            store.add_output(output)
        assert not store.list_outputs()


async def test_first_materialization_survives_concurrent_and_repeated_registration(tmp_path: Path) -> None:
    path = tmp_path / "analysis"
    n = NumberParameter(id="n", label="N", min=1, max=3, step=1, default=1)
    with OutputStore.create(path) as first, OutputStore.open(path) as second:
        source = first.add_parameterized_artifact_source("db", [n], "SELECT value FROM t WHERE id={{ n }}")

        async def register(store: OutputStore, value: int) -> str:
            return await store.cache_parameterized_result(
                source.id,
                "duckdb",
                {"n": 1},
                "SELECT value FROM t WHERE id=1",
                ExecResult(df=pd.DataFrame({"v": [value]})),
            )

        left, right = await asyncio.gather(register(first, 10), register(second, 20))
        assert left == right
        original = await first.get_result(left)
        saved = first.add_output(
            OutputSpec(parameters=[n], sources=[source], artifacts=[TableArtifactSpec(id="table", source_id=source.id)])
        )
        assert await register(second, 30) == left
    with OutputStore.open(path) as reopened:
        assert [row.id for row in reopened.list_results()] == [left]
        assert list((path / "results").glob("*.parquet")) == [path / "results" / f"{left}.parquet"]
        assert saved.id is not None
        resolved = await OutputResolver(reopened).resolve(reopened.get_output(saved.id))
        card = resolved.artifacts[0]
        assert isinstance(card, ResolvedTableArtifact)
        assert card.result.metadata.id == left
        pd.testing.assert_frame_equal(card.result.df, original.df)


@pytest.mark.parametrize("damage", [None, "missing", "corrupt"])
async def test_materializations_reopen_without_execution(tmp_path: Path, damage: str | None) -> None:
    path = tmp_path / "analysis"
    n = NumberParameter(id="n", label="N", min=1, max=3, step=1, default=1)
    with OutputStore.create(path) as store:
        source = store.add_parameterized_artifact_source("offline", [n], "SELECT {{ n }} AS n")
        for value in (1, 2):
            await store.cache_parameterized_result(
                source.id, "duckdb", {"n": value}, f"SELECT {value} AS n", ExecResult(df=pd.DataFrame({"n": [value]}))
            )
        saved = store.add_output(
            OutputSpec(parameters=[n], sources=[source], artifacts=[TableArtifactSpec(id="table", source_id=source.id)])
        )
    file = path / "results" / "R2.parquet"
    if damage == "missing":
        file.unlink()
    elif damage == "corrupt":
        file.write_bytes(b"invalid")
    with OutputStore.open(path) as store:
        assert store.artifact_source_parameters(source.id) == [n]
        resolver = OutputResolver(store, registry=DataConnectorRegistry())
        assert saved.id is not None
        spec = store.get_output(saved.id)
        default = (await resolver.resolve(spec)).artifacts[0]
        assert isinstance(default, ResolvedTableArtifact)
        assert default.result.metadata.id == "R1"
        artifact = (await resolver.resolve(spec, {"n": 2})).artifacts[0]
        if damage:
            assert isinstance(artifact, UnavailableArtifact)
            assert "Cannot load stored result R2" in artifact.reason
        else:
            assert isinstance(artifact, ResolvedTableArtifact)
            assert artifact.result.metadata.id == "R2"


async def test_discover_outputs_without_loading_data(tmp_path: Path) -> None:
    path = tmp_path / "analysis"
    with OutputStore.create(path) as store:
        source = await store.add_fixed_artifact_source(
            "db", "duckdb", "SELECT 1", ExecResult(df=pd.DataFrame({"n": [1]}))
        )
        chart = store.add_chart_artifact(source.id, {"mark": "bar"})
        unused = store.add_chart_artifact(source.id, {"mark": "point"})
        table = TableArtifactSpec(id="rows", label="Sales", source_id=source.id)
        draft = OutputSpec(sources=[source], artifacts=[table, chart])
        first = store.add_output(draft)
        second = store.add_output(OutputSpec(sources=[source], artifacts=[chart]))
        assert draft.id is None
        assert first.id == "OUT1" and second.id == "OUT2"
        draft.artifacts.clear()
        assert first.artifacts == [table, chart]
    with OutputStore.open(path) as store:
        assert store.list_outputs() == [first, second]
        assert store.list_artifact_sources() == [source]
        assert store.list_artifacts() == [chart, unused]
        assert [result.id for result in store.list_results()] == [source.result_id]
        assert store._results.in_memory_count == 0
        assert store.add_output(second).id == "OUT3"
        assert second.id == "OUT2"
        resolved = await OutputResolver(store).resolve(store.get_output("OUT1"))
        assert [card.label for card in resolved.artifacts] == ["Sales", None]


async def test_concurrent_handles_reserve_distinct_payloads(tmp_path: Path) -> None:
    path = tmp_path / "analysis"
    with OutputStore.create(path) as first, OutputStore.open(path) as second:
        sources = await asyncio.gather(
            *(
                store.add_fixed_artifact_source("db", "duckdb", f"SELECT {i}", ExecResult(df=pd.DataFrame({"n": [i]})))
                for i, store in enumerate([first, second, first, second])
            )
        )
    with OutputStore.open(path) as store:
        for i, source in enumerate(sources):
            result = await OutputResolver(store).resolve_artifact_source(source.id)
            assert result.df is not None and result.df.at[0, "n"] == i
