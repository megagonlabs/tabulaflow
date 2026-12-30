from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from tabulaflow._paths import SessionPaths
from tabulaflow.agents.tools.connect_data_source import ConnectDataSourceTool
from tabulaflow.app.session import AppSession
from tabulaflow.app.session_store import SessionStore
from tabulaflow.app.tui.commands import handle_command
from tabulaflow.data import registry
from tabulaflow.data.catalog import DataSourceDefinition
from tabulaflow.data.connect import open_source_async
from tabulaflow.data.registry import SourceUnavailableError
from tabulaflow.data.source import (
    CatalogSource,
    FileSource,
    ManualReconnect,
    SavedSource,
    URLSource,
    parse_source,
    source_for_storage,
)


async def test_reopen_sources_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    paths = SessionPaths(tmp_path / "session")
    monkeypatch.setattr("tabulaflow.app.sample_data.autoconnect_sample", AsyncMock(return_value=False))
    sales = tmp_path / "sales.csv"
    sales.write_text("amount\n1\n")
    other = tmp_path / "other.csv"
    other.write_text("amount\n2\n")
    app = await AppSession.create(llm_config=None, session_paths=paths, working_dir=tmp_path)
    try:
        await handle_command("/connect sales.csv --alias sales", app)
        await ConnectDataSourceTool(app.registry).execute("other.csv", "other")
        assert "sales" in app.registry
    finally:
        await app.close()
    sales.write_text("amount\n42\n")
    other.rename(tmp_path / "moved.csv")
    monkeypatch.chdir(paths.root)
    connect = AsyncMock(wraps=open_source_async)
    monkeypatch.setattr(registry, "open_source_async", connect)
    app = await AppSession.open(llm_config=None, session_paths=paths)
    try:
        assert set(app.registry.list_aliases()) == {"workspace", "sales", "other"}
        connect.assert_not_called()
        assert not paths.data_dir.exists()
        with pytest.raises(SourceUnavailableError, match="file was not found"):
            await app.registry.resolve_async("other")
        connect.assert_awaited_once()
        connect.reset_mock()
        first, second = await asyncio.gather(app.registry.resolve_async("sales"), app.registry.resolve_async("sales"))
        assert first is second
        connect.assert_awaited_once()
        result = await first.run_query_async("SELECT amount FROM sales")
        assert result.df is not None and result.df.iat[0, 0] == 42
        assert await app.disconnect_source("other")
    finally:
        await app.close()
    store = SessionStore.open(paths.session_db_path)
    assert list(store.list_registrations()) == ["sales"]
    store.close()


@pytest.mark.parametrize("persistent", [False, True])
async def test_file_dispatch_is_independent_of_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, persistent: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    store = SessionStore.create(tmp_path / "session.sqlite") if persistent else None
    try:
        async with registry.DataConnectorRegistry(registration_store=store) as sources:
            with pytest.raises(FileNotFoundError, match="no such file: .*missing.csv"):
                await sources.connect_async("missing.csv", alias="sales")
            with pytest.raises(ValueError, match="at least one data source"):
                await sources.connect_async([], alias="sales")
            with pytest.raises(ValueError, match="only for local data files"):
                await sources.connect_async(["sales.csv", "postgresql://example.org/db"], alias="sales")
            assert "sales" not in sources
    finally:
        if store is not None:
            store.close()


def test_registration_conversion_is_offline(tmp_path: Path) -> None:
    missing = str(tmp_path / "missing.csv")
    assert parse_source(missing) == FileSource(paths=(missing,))
    assert parse_source("wikidata") == CatalogSource(catalog_id="wikidata")


def test_sensitive_urls_require_manual_reconnection(tmp_path: Path) -> None:
    path = tmp_path / "session.sqlite"
    store = SessionStore.create(path)
    for alias, source in [
        ("db", "postgresql://user:private_marker@localhost/db"),
        ("graph", "neo4j://example.org?token=private_marker"),
    ]:
        parsed = parse_source(source, definitions=())
        assert "private_marker" not in repr(parsed)
        registration = source_for_storage(parsed)
        store.add_registration(alias, registration)
        assert registration == ManualReconnect()
    store.close()
    assert b"private_marker" not in path.read_bytes()


async def test_manual_reconnection_does_not_attempt_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SessionStore.create(tmp_path / "session.sqlite")
    connect = AsyncMock()
    monkeypatch.setattr("tabulaflow.data.connect.connect_url_async", connect)
    try:
        store.add_registration("warehouse", ManualReconnect())
        store.add_registration("removed", CatalogSource(catalog_id="removed"))
        store.add_registration("graph", URLSource(url="neo4j+s://example.org"))
        async with registry.DataConnectorRegistry(registration_store=store) as sources:
            assert sources.connection_status("warehouse") == "manual_reconnect_required"
            assert sources.connection_status("graph") == "disconnected"
            with pytest.raises(SourceUnavailableError, match="requires reconnection"):
                await sources.resolve_async("warehouse")
            with pytest.raises(SourceUnavailableError, match="no longer configured"):
                await sources.resolve_async("removed")
            connect.assert_not_called()
    finally:
        store.close()


async def test_reopen_preserves_source_identity_when_catalog_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore.create(tmp_path / "session.sqlite")
    path = tmp_path / "sales.csv"
    path.write_text("amount\n42\n")
    url = "neo4j+s://example.org"
    current = "neo4j+s://current.example.org"
    definitions = (
        DataSourceDefinition("sales", str(path), "new file description"),
        DataSourceDefinition("graph", url, "new URL description"),
        DataSourceDefinition("curated", current, "current catalog description"),
    )
    remote = AsyncMock()
    remote.return_value.global_id = "remote"
    remote.return_value.schema.description = None
    monkeypatch.setattr("tabulaflow.data.connect.connect_url_async", remote)
    try:
        async with registry.DataConnectorRegistry(registration_store=store, definitions=()) as sources:
            await sources.connect_async(str(path), alias="file")
            await sources.connect_async(url, alias="url")
        store.add_registration("catalog", CatalogSource(catalog_id="curated"))
        async with registry.DataConnectorRegistry(registration_store=store, definitions=definitions) as sources:
            file = await sources.resolve_async("file")
            assert "new file description" not in (file.schema.description or "")
            direct = await sources.resolve_async("url")
            assert direct.schema.description is None
            curated = await sources.resolve_async("catalog")
            assert [call.args[0] for call in remote.await_args_list] == [url, url, current]
            assert curated.schema.description == "current catalog description"
        async with registry.DataConnectorRegistry(registration_store=store, definitions=definitions * 2) as sources:
            with pytest.raises(SourceUnavailableError, match="ambiguous"):
                await sources.resolve_async("catalog")
            assert remote.await_count == 3
    finally:
        store.close()


def test_registration_variants_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "session.sqlite"
    registrations: dict[str, SavedSource] = {
        "files": FileSource(paths=(str(tmp_path / "a.csv"), str(tmp_path / "b.csv"))),
        "catalog": CatalogSource(catalog_id="wikidata"),
        "remote": URLSource(url="neo4j+s://example.org"),
        "manual": ManualReconnect(),
    }
    store = SessionStore.create(path)
    try:
        for alias, registration in registrations.items():
            store.add_registration(alias, registration)
    finally:
        store.close()
    reopened = SessionStore.open(path)
    try:
        assert reopened.list_registrations() == registrations
        assert list(reopened.list_registrations()) == list(registrations)
        with pytest.raises(sqlite3.IntegrityError):
            reopened.add_registration("files", ManualReconnect())
        assert reopened.list_registrations() == registrations
    finally:
        reopened.close()


def test_registration_requires_usable_paths_and_safe_endpoints() -> None:
    with pytest.raises(ValueError):
        FileSource(paths=())
    with pytest.raises(ValueError):
        FileSource(paths=("relative.csv",))
    with pytest.raises(ValueError):
        URLSource(url="postgresql://user:private_marker@localhost/db")
    with pytest.raises(ValueError):
        URLSource(url="neo4j://example.org?token=private_marker")


def test_v3_directory_migration(tmp_path: Path) -> None:
    path = tmp_path / "session.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript("""PRAGMA user_version=3;
        CREATE TABLE data_sources(id, alias, source);
        CREATE TABLE conversations(id);
        INSERT INTO conversations VALUES (7);
        CREATE TABLE session(id, active_conversation_id, project_dir TEXT);
        """)
        db.execute("INSERT INTO session VALUES (1, 7, ?)", (str(tmp_path),))
    db.close()
    store = SessionStore.open(path)
    try:
        assert store.working_dir == tmp_path
        assert store.active_conversation.id == 7
    finally:
        store.close()


def test_store_rejects_unsupported_version(tmp_path: Path) -> None:
    path = tmp_path / "session.sqlite"
    SessionStore.create(path).close()
    db = sqlite3.connect(path)
    try:
        assert db.execute("PRAGMA user_version").fetchone() == (4,)
        db.execute("PRAGMA user_version = 999")
    finally:
        db.close()
    with pytest.raises(ValueError, match="Unsupported session version 999"):
        SessionStore.open(path)


@pytest.mark.parametrize("alias", ["", " sales", "sales "])
async def test_invalid_saved_alias_preserves_runtime(tmp_path: Path, alias: str) -> None:
    paths = SessionPaths(tmp_path / "session")
    app = await AppSession.create(llm_config=None, session_paths=paths, working_dir=tmp_path)
    await app.close()
    paths.runtime_dir.mkdir()
    marker = paths.runtime_dir / "marker"
    marker.touch()
    store = SessionStore.open(paths.session_db_path)
    try:
        store.add_registration(alias, ManualReconnect())
    finally:
        store.close()
    with pytest.raises(ValueError, match="Alias must be nonempty"):
        await AppSession.open(llm_config=None, session_paths=paths)
    assert marker.exists()


def test_store_never_recreates_missing_or_invalid_state(tmp_path: Path) -> None:

    path = tmp_path / "session.sqlite"
    with pytest.raises(FileNotFoundError):
        SessionStore.open(path)
    assert not path.exists()
    store = SessionStore.create(path)
    store.close()
    with pytest.raises(FileExistsError):
        SessionStore.create(path)
    db = sqlite3.connect(path)
    with db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO data_sources(alias, source) VALUES ('bad', 'invalid')")
        db.execute(
            "INSERT INTO data_sources(alias, source) VALUES (?, ?)", ("bad", '{"kind":"catalog","catalog_id":""}')
        )
    store = SessionStore.open(path)
    with pytest.raises(ValueError):
        store.list_registrations()
    store.close()
    db.close()


async def test_failed_commit_closes_connector(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SessionStore.create(tmp_path / "session.sqlite")
    connector = AsyncMock(global_id="sales")
    monkeypatch.setattr(registry, "open_source_async", AsyncMock(return_value=connector))

    def fail(alias: str, registration: SavedSource) -> None:
        raise OSError("full")

    monkeypatch.setattr(store, "add_registration", fail)
    async with registry.DataConnectorRegistry(registration_store=store) as sources:
        with pytest.raises(OSError):
            await sources.connect_async("sales.csv", alias="sales")
        assert "sales" not in sources
        connector.close_async.assert_awaited_once()
    store.close()


async def test_disconnect_during_acquisition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SessionStore.create(tmp_path / "session.sqlite")
    store.add_registration("graph", CatalogSource(catalog_id="wikidata"))
    started, release = asyncio.Event(), asyncio.Event()
    connector = AsyncMock(global_id="graph")

    async def open_source(*args: object, **kwargs: object) -> object:
        started.set()
        await release.wait()
        return connector

    monkeypatch.setattr(registry, "open_source_async", open_source)
    async with registry.DataConnectorRegistry(registration_store=store) as sources:
        task = asyncio.create_task(sources.resolve_async("graph"))
        await started.wait()
        assert await sources.remove_async("graph")
        release.set()
        with pytest.raises(SourceUnavailableError):
            await task
        assert "graph" not in sources
        connector.close_async.assert_awaited_once()
    store.close()
