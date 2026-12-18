"""Session-level output store with LRU DataFrame spill to Parquet."""

from __future__ import annotations

import asyncio
import os
import tempfile
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
import math
from pathlib import Path
from types import TracebackType
from typing import NoReturn, Self

import jinja2
from jinja2.sandbox import SandboxedEnvironment
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

import tabulaflow.output.graphs as graphs
import tabulaflow.output.maps as maps
from tabulaflow.core.dataframe import deserialize_dataframe, serialize_dataframe
from tabulaflow.core.results import ExecResult, GraphResult
from tabulaflow.core.schema import QueryLanguage
from tabulaflow.output._catalog import Catalog
from tabulaflow.output.specs import (
    ArtifactSpec,
    ArtifactSpecError,
    ChartArtifactSpec,
    FixedArtifactSource,
    GraphArtifactSpec,
    MapArtifactSpec,
    OutputId,
    OutputSpec,
    ParameterSpec,
    ParameterizedArtifactSource,
    ResultId,
    Selection,
    ArtifactSource,
    ArtifactSourceId,
)

_SOURCE: TypeAdapter[ArtifactSource] = TypeAdapter(ArtifactSource)
_ARTIFACT: TypeAdapter[ArtifactSpec] = TypeAdapter(ArtifactSpec)

__all__ = [
    "OutputStore",
    "ResultMetadata",
    "MaterializedResult",
    "ArtifactSourceResolutionError",
    "ArtifactSourceNotApplicable",
    "render_parameterized_query",
]


class ResultMetadata(BaseModel):
    """Metadata for a concrete materialized result; data lives in runtime storage."""

    model_config = ConfigDict(extra="forbid")

    id: ResultId
    connector_alias: str
    query: str
    query_language: QueryLanguage
    parameter_selection: Selection = Field(default_factory=dict)
    row_count: int | None = None
    columns: list[str] | None = None
    affected_rows: int | None = None
    latency_seconds: float | None = None


class ArtifactSourceNotApplicable(Exception):
    """A parameterized artifact source does not apply to a selection."""


class ArtifactSourceResolutionError(RuntimeError):
    """An artifact source could not be resolved to a materialized result."""


def _not_applicable(reason: object = "not applicable") -> NoReturn:
    raise ArtifactSourceNotApplicable(str(reason))


_JINJA_ENV = SandboxedEnvironment(undefined=jinja2.StrictUndefined, trim_blocks=True, lstrip_blocks=True)
_JINJA_ENV.globals["not_applicable"] = _not_applicable


class _StoredResultEntry(BaseModel):
    """Internal metadata and storage pointers for one materialized result."""

    metadata: ResultMetadata
    has_dataframe: bool = False
    graph: GraphResult | None = None


@dataclass(frozen=True)
class MaterializedResult:
    """Materialized query result with provenance metadata.

    Consumers must treat ``df`` as read-only because it may reference the
    session cache directly.
    """

    metadata: ResultMetadata
    df: pd.DataFrame | None = None
    graph: GraphResult | None = None

    def __post_init__(self) -> None:
        if self.graph is not None and self.df is None:
            raise ValueError("a graph result requires a tabular result")


class _ResultDataFrameStore:
    """Parquet-backed store for tabular query results, with a small memory cache."""

    def __init__(self, *, max_in_memory: int, spill_dir: Path | None = None) -> None:
        self._max_in_memory = max_in_memory
        self._spill_dir = spill_dir
        self._cache: OrderedDict[str, pd.DataFrame] = OrderedDict()

    async def put_dataframe(self, storage_key: str, df: pd.DataFrame) -> str:
        if self._spill_dir is not None:
            await self._persist(storage_key, df)
        self._cache[storage_key] = df
        self._cache.move_to_end(storage_key)
        self._evict()
        return storage_key

    def discard(self, storage_key: str) -> None:
        self._cache.pop(storage_key, None)
        if self._spill_dir is not None:
            self._path(storage_key).unlink(missing_ok=True)

    async def get_result_dataframe(self, storage_key: str) -> pd.DataFrame:
        if storage_key in self._cache:
            self._cache.move_to_end(storage_key)
            return self._cache[storage_key]
        if self._spill_dir is None:
            raise ArtifactSourceResolutionError(f"No stored result for {storage_key}")
        try:
            df = await asyncio.to_thread(self._read, self._path(storage_key))
        except (OSError, ValueError) as exc:
            raise ArtifactSourceResolutionError(f"Cannot load stored result {storage_key}: {exc}") from exc
        self._cache[storage_key] = df
        self._cache.move_to_end(storage_key)
        self._evict()
        return df

    def has_in_memory(self, storage_key: str) -> bool:
        return storage_key in self._cache

    @property
    def in_memory_count(self) -> int:
        return len(self._cache)

    def _path(self, storage_key: str) -> Path:
        assert self._spill_dir is not None
        return self._spill_dir / f"{storage_key}.parquet"

    @staticmethod
    def _read(path: Path) -> pd.DataFrame:
        return deserialize_dataframe(path.read_bytes())

    @staticmethod
    def _write(path: Path, df: pd.DataFrame) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = serialize_dataframe(df)
        file = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False)
        temporary = Path(file.name)
        try:
            with file:
                file.write(payload)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    async def _persist(self, storage_key: str, df: pd.DataFrame) -> None:
        await asyncio.to_thread(self._write, self._path(storage_key), df)

    def _evict(self) -> None:
        if self._spill_dir is None:
            return
        while len(self._cache) > self._max_in_memory:
            self._cache.popitem(last=False)


class OutputStore:
    """Store analytical results, sources and artifacts.

    Use ``create`` or ``open`` for a durable directory. The default constructor
    keeps the catalog in memory even when spilling DataFrames to disk.

    Args:
        max_in_memory: Maximum cached DataFrames when backed by disk.
        spill_dir: Optional temporary Parquet directory, not a reopenable store.
    """

    def __init__(self, *, max_in_memory: int = 5, spill_dir: Path | None = None) -> None:
        self._initialize(None, max_in_memory, spill_dir, create=True)

    @classmethod
    def create(cls, path: str | Path, *, max_in_memory: int = 5) -> Self:
        """Create a persistent store in a new directory, failing if it already exists."""
        return cls._from_directory(path, max_in_memory, create=True)

    @classmethod
    def open(cls, path: str | Path, *, max_in_memory: int = 5) -> Self:
        """Open an existing store without loading its DataFrames or executing queries."""
        return cls._from_directory(path, max_in_memory, create=False)

    @classmethod
    def _from_directory(cls, path: str | Path, max_in_memory: int, *, create: bool) -> Self:
        directory = Path(path).resolve()
        store = cls.__new__(cls)
        store._initialize(directory, max_in_memory, directory / "results", create=create)
        return store

    def _initialize(self, directory: Path | None, max_in_memory: int, spill_dir: Path | None, *, create: bool) -> None:
        if max_in_memory < 1:
            raise ValueError("max_in_memory must be >= 1")
        self._catalog = Catalog(directory, create=create)
        self._results = _ResultDataFrameStore(max_in_memory=max_in_memory, spill_dir=spill_dir)

    def close(self) -> None:
        """Release the catalog connection. Successful writes are already committed."""
        self._catalog.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    async def add_fixed_artifact_source(
        self,
        connector_alias: str,
        query_language: QueryLanguage,
        query: str,
        exec_result: ExecResult,
    ) -> FixedArtifactSource:
        """Store a query result and create a fixed artifact source for it."""
        result_id = self._catalog.reserve_id("R")
        source_id = self._catalog.reserve_id("S")
        entry = await self._prepare_result(result_id, connector_alias, query_language, query, exec_result)
        source = FixedArtifactSource(id=source_id, result_id=result_id)
        self._catalog.register_fixed_source(source, entry)
        return source

    def artifact_source_parameters(self, source_id: str) -> list[ParameterSpec]:
        """Return the parameter definitions required by ``source_id``."""
        source = self.get_artifact_source(source_id)
        if not isinstance(source, ParameterizedArtifactSource):
            return []
        return [self._catalog.get_parameter(parameter_id) for parameter_id in source.parameter_ids]

    def add_parameterized_artifact_source(
        self,
        connector_alias: str,
        parameters: list[ParameterSpec],
        query_template: str,
    ) -> ParameterizedArtifactSource:
        """Create a parameterized artifact source from parameters and a query template."""
        source_id = self._catalog.reserve_id("S")
        source = ParameterizedArtifactSource(
            id=source_id,
            parameter_ids=[parameter.id for parameter in parameters],
            connector_alias=connector_alias,
            query_template=query_template,
        )
        self._catalog.register_parameterized_source(source, parameters)
        return source

    async def cache_parameterized_result(
        self,
        source_id: str,
        query_language: QueryLanguage,
        selection: Selection,
        query: str,
        exec_result: ExecResult,
    ) -> ResultId:
        """Return the first result registered for this source and selection."""
        source = self.get_artifact_source(source_id)
        if not isinstance(source, ParameterizedArtifactSource):
            raise ValueError(f"source {source_id!r} is not parameterized")
        existing = self.cached_result_id(source_id, selection)
        if existing is not None:
            return existing
        result_id = self._catalog.reserve_id("R")
        entry = await self._prepare_result(
            result_id, source.connector_alias, query_language, query, exec_result, selection=selection
        )
        registered = self._catalog.register_materialization(source.id, entry)
        if registered != result_id and entry.has_dataframe:
            self._results.discard(result_id)
        return registered

    async def _prepare_result(
        self,
        result_id: str,
        connector_alias: str,
        query_language: QueryLanguage,
        query: str,
        exec_result: ExecResult,
        *,
        selection: Selection | None = None,
    ) -> _StoredResultEntry:
        """Register one result under ``result_id``."""
        if exec_result.error is not None:
            raise ArtifactSourceResolutionError(exec_result.error.message)
        df = exec_result.df
        if df is not None:
            try:
                await self._results.put_dataframe(result_id, df)
            except (OSError, TypeError, ValueError) as exc:
                raise ArtifactSourceResolutionError(
                    f"query succeeded, but its result could not be stored: {exc}"
                ) from exc
        row_count = len(df) if df is not None else None
        columns = [str(column) for column in df.columns] if df is not None else None
        metadata = ResultMetadata(
            id=result_id,
            connector_alias=connector_alias,
            query=query,
            query_language=query_language,
            parameter_selection={} if selection is None else dict(selection),
            row_count=row_count,
            columns=columns,
            affected_rows=exec_result.affected_rows,
            latency_seconds=exec_result.latency_seconds,
        )
        return _StoredResultEntry(metadata=metadata, has_dataframe=df is not None, graph=exec_result.graph)

    def list_results(self) -> list[ResultMetadata]:
        """List result metadata in registration order without loading DataFrames or graphs."""
        return [ResultMetadata.model_validate_json(payload) for payload in self._catalog.result_metadata()]

    def list_artifact_sources(self) -> list[ArtifactSource]:
        """List fixed and parameterized sources in registration order."""
        return [_SOURCE.validate_json(payload) for payload in self._catalog.payloads("source")]

    def list_artifacts(self) -> list[ArtifactSpec]:
        """List registered visualizations, including those not shown in any output."""
        return [_ARTIFACT.validate_json(payload) for payload in self._catalog.payloads("artifact")]

    def add_output(self, output: OutputSpec) -> OutputSpec:
        """Save a copy with a fresh store-local ID, leaving the input unchanged."""
        saved = output.model_copy(deep=True, update={"id": self._catalog.reserve_id("OUT")})
        self._catalog.register_output(saved)
        return saved

    def get_output(self, output_id: OutputId) -> OutputSpec:
        """Retrieve an output specification by ID without resolving its data."""
        return OutputSpec.model_validate_json(self._catalog.get("output", output_id))

    def list_outputs(self) -> list[OutputSpec]:
        """List saved outputs with their store-local IDs in registration order."""
        return [OutputSpec.model_validate_json(payload) for payload in self._catalog.payloads("output")]

    def get_artifact_source(self, source_id: str) -> ArtifactSource:
        """Return a previously stored artifact source."""
        return _SOURCE.validate_json(self._catalog.get("source", source_id))

    def cached_result_id(self, source_id: ArtifactSourceId, selection: Selection) -> ResultId | None:
        """Look up a materialization by its complete source-local selection."""
        return self._catalog.cached_result_id(source_id, selection)

    async def get_result(self, result_id: ResultId) -> MaterializedResult:
        """Return a materialized result by ID, loading its data only when needed."""
        try:
            payload = self._catalog.get("result", result_id)
        except KeyError:
            raise ArtifactSourceResolutionError(f"No result with id {result_id}") from None
        entry = _StoredResultEntry.model_validate_json(payload)
        df = await self._results.get_result_dataframe(result_id) if entry.has_dataframe else None
        return MaterializedResult(metadata=entry.metadata, df=df, graph=entry.graph)

    def add_chart_artifact(
        self, source_id: ArtifactSourceId, spec: Mapping[str, object], label: str | None = None
    ) -> ChartArtifactSpec:
        """Store a chart artifact under a ``CHART<n>`` id."""
        self.get_artifact_source(source_id)
        artifact_id = self._catalog.reserve_id("CHART")
        artifact = ChartArtifactSpec(id=artifact_id, label=label, source_id=source_id, spec=dict(spec))
        self._catalog.register_artifact(artifact)
        return artifact

    def add_map_artifact(
        self, source_ids: list[ArtifactSourceId], spec: Mapping[str, object], label: str | None = None
    ) -> MapArtifactSpec:
        """Store a map artifact under a ``MAP<n>`` id."""
        self._validate_map_sources(source_ids, spec)
        artifact_id = self._catalog.reserve_id("MAP")
        artifact = MapArtifactSpec(id=artifact_id, label=label, source_ids=source_ids, spec=dict(spec))
        self._catalog.register_artifact(artifact)
        return artifact

    def add_graph_artifact(
        self, source_ids: list[ArtifactSourceId], spec: Mapping[str, object], label: str | None = None
    ) -> GraphArtifactSpec:
        """Store a graph artifact under a ``GRAPH<n>`` id."""
        self._validate_graph_sources(source_ids, spec)
        artifact_id = self._catalog.reserve_id("GRAPH")
        artifact = GraphArtifactSpec(id=artifact_id, label=label, source_ids=source_ids, spec=dict(spec))
        self._catalog.register_artifact(artifact)
        return artifact

    def _validate_map_sources(self, source_ids: list[ArtifactSourceId], spec: Mapping[str, object]) -> None:
        parsed = maps.parse_map_spec(spec)
        self._validate_artifact_sources(
            kind="map",
            declared=source_ids,
            referenced=maps.referenced_source_ids(parsed),
        )

    def _validate_graph_sources(self, source_ids: list[ArtifactSourceId], spec: Mapping[str, object]) -> None:
        parsed = graphs.parse_graph_spec(spec)
        self._validate_artifact_sources(
            kind="graph",
            declared=source_ids,
            referenced=graphs.referenced_source_ids(parsed),
        )

    def _validate_artifact_sources(
        self,
        *,
        kind: str,
        declared: list[ArtifactSourceId],
        referenced: list[ArtifactSourceId],
    ) -> None:
        if len(declared) != len(set(declared)):
            raise ArtifactSpecError(f"{kind} artifact source_ids must be unique")
        for source_id in declared:
            self.get_artifact_source(source_id)
        if set(declared) != set(referenced):
            raise ArtifactSpecError(
                f"{kind} artifact source_ids {declared!r} do not match spec source_ids {referenced!r}"
            )

    def get_artifact(self, artifact_id: str) -> ArtifactSpec:
        """Return a previously stored chart, map, or graph artifact definition."""
        return _ARTIFACT.validate_json(self._catalog.get("artifact", artifact_id))


def render_parameterized_query(query_template: str, selection: Selection) -> str:
    """Render a parameterized-source query template with validated scalar values."""
    for name, value in selection.items():
        if isinstance(value, bool):
            raise ValueError(f"{name} must not be boolean")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
    return _JINJA_ENV.from_string(query_template).render(**selection)
