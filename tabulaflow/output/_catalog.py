"""Transactional metadata for in-memory and directory-backed output stores."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from threading import Lock
from typing import TYPE_CHECKING
import weakref

from pydantic import BaseModel, TypeAdapter

from tabulaflow.output.specs import (
    ArtifactSpec,
    FixedArtifactSource,
    OutputSpec,
    ParameterizedArtifactSource,
    ParameterSpec,
    Selection,
    canonical_selection_key,
)

if TYPE_CHECKING:
    from tabulaflow.output.store import _StoredResultEntry

_PARAMETER: TypeAdapter[ParameterSpec] = TypeAdapter(ParameterSpec)

_VERSION = 1
_SCHEMA = """
BEGIN;
CREATE TABLE counters (prefix TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE resources (
    kind TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (kind, id)
);
CREATE TABLE materializations (
    source_id TEXT NOT NULL, selection TEXT NOT NULL, result_id TEXT NOT NULL,
    PRIMARY KEY (source_id, selection)
);
"""


class Catalog:
    def __init__(self, directory: Path | None, *, create: bool) -> None:
        self._lock = Lock()
        if directory is None:
            self._db = sqlite3.connect(":memory:", check_same_thread=False)
        else:
            path = directory / "catalog.sqlite"
            if create:
                directory.mkdir(mode=0o700, parents=True)
                path.touch(mode=0o600, exist_ok=False)
            elif not path.is_file():
                raise FileNotFoundError(path)
            self._db = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, check_same_thread=False)
        self._close = weakref.finalize(self, self._db.close)
        try:
            if create:
                with self._db:
                    self._db.executescript(_SCHEMA)
                    self._db.execute(f"PRAGMA user_version = {_VERSION}")
            else:
                version = self._db.execute("PRAGMA user_version").fetchone()[0]
                if version != _VERSION:
                    raise ValueError(f"Unsupported output catalog version {version}; expected {_VERSION}")
                self._db.execute("SELECT id FROM resources LIMIT 0")
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        with self._lock:
            self._close()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            yield

    def reserve_id(self, prefix: str) -> str:
        with self._transaction():
            self._db.execute(
                "INSERT INTO counters VALUES (?, 1) ON CONFLICT(prefix) DO UPDATE SET value = value + 1", (prefix,)
            )
            value = self._db.execute("SELECT value FROM counters WHERE prefix = ?", (prefix,)).fetchone()[0]
            return f"{prefix}{value}"

    def _insert(self, kind: str, key: str, resource: BaseModel) -> None:
        self._db.execute("INSERT INTO resources VALUES (?, ?, ?)", (kind, key, resource.model_dump_json()))

    def _lookup(self, kind: str, key: str) -> str | None:
        row = self._db.execute("SELECT payload FROM resources WHERE kind = ? AND id = ?", (kind, key)).fetchone()
        return None if row is None else row[0]

    def get(self, kind: str, key: str) -> str:
        with self._lock:
            payload = self._lookup(kind, key)
        if payload is None:
            raise KeyError(f"No {kind} with id {key}")
        return payload

    def get_parameter(self, key: str) -> ParameterSpec:
        return _PARAMETER.validate_json(self.get("parameter", key))

    def payloads(self, kind: str) -> list[str]:
        with self._lock:
            rows = self._db.execute("SELECT payload FROM resources WHERE kind = ? ORDER BY rowid", (kind,))
            return [row[0] for row in rows]

    def result_metadata(self) -> list[str]:
        with self._lock:
            rows = self._db.execute(
                "SELECT json_extract(payload, '$.metadata') FROM resources WHERE kind = 'result' ORDER BY rowid"
            )
            return [row[0] for row in rows]

    def register_output(self, output: OutputSpec) -> None:
        if output.id is None:
            raise ValueError("A registered output requires an ID")
        parameters = {parameter.id: parameter for parameter in output.parameters}
        with self._transaction():
            for source in output.sources:
                if isinstance(source, FixedArtifactSource):
                    if self._lookup("result", source.result_id) is None:
                        raise ValueError(f"Unknown result {source.result_id!r}")
                    continue
                stored = self._lookup("source", source.id)
                if stored is None or ParameterizedArtifactSource.model_validate_json(stored) != source:
                    raise ValueError(f"Parameterized source {source.id!r} does not match the store")
                for key in source.parameter_ids:
                    definition = self._lookup("parameter", key)
                    if definition is None or _PARAMETER.validate_json(definition) != parameters[key]:
                        raise ValueError(f"Parameter {key!r} does not match the store")
            self._insert("output", output.id, output)

    def register_fixed_source(self, source: FixedArtifactSource, entry: _StoredResultEntry) -> None:
        with self._transaction():
            self._insert("result", entry.metadata.id, entry)
            self._insert("source", source.id, source)

    def register_parameterized_source(
        self, source: ParameterizedArtifactSource, parameters: list[ParameterSpec]
    ) -> None:
        with self._transaction():
            for parameter in parameters:
                existing = self._lookup("parameter", parameter.id)
                if existing is None:
                    self._insert("parameter", parameter.id, parameter)
                elif _PARAMETER.validate_json(existing) != parameter:
                    raise ValueError(f"parameter {parameter.id!r} already exists with a different definition")
            self._insert("source", source.id, source)

    def register_artifact(self, artifact: ArtifactSpec) -> None:
        with self._transaction():
            self._insert("artifact", artifact.id, artifact)

    def register_materialization(self, source_id: str, entry: _StoredResultEntry) -> str:
        selection = canonical_selection_key(entry.metadata.parameter_selection)
        with self._transaction():
            existing = self._lookup_materialization(source_id, selection)
            if existing is not None:
                return existing
            self._insert("result", entry.metadata.id, entry)
            self._db.execute("INSERT INTO materializations VALUES (?, ?, ?)", (source_id, selection, entry.metadata.id))
            return entry.metadata.id

    def cached_result_id(self, source_id: str, selection: Selection) -> str | None:
        with self._lock:
            return self._lookup_materialization(source_id, canonical_selection_key(selection))

    def _lookup_materialization(self, source_id: str, selection: str) -> str | None:
        row = self._db.execute(
            "SELECT result_id FROM materializations WHERE source_id = ? AND selection = ?", (source_id, selection)
        ).fetchone()
        return None if row is None else row[0]
