"""Tests for data connector registry lifecycle behavior."""

import asyncio
from typing import cast

import pytest

from tabulaflow.data.protocols import DataConnector
from tabulaflow.data.registry import DataConnectorRegistry


class CloseRecorder:
    language = "sqlite"
    schema = None
    backend = "sqlite"
    read_only = True

    def __init__(self, global_id: str, *, error: Exception | None = None) -> None:
        self.global_id = global_id
        self.error = error
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.closed = False

    async def close_async(self) -> None:
        self.started.set()
        await self.release.wait()
        self.closed = True
        if self.error is not None:
            raise self.error


def _register(registry: DataConnectorRegistry, alias: str, connector: CloseRecorder) -> None:
    registry.register(cast(DataConnector, connector), alias=alias)


async def test_close_all_removes_aliases_and_attempts_every_close() -> None:
    registry = DataConnectorRegistry()
    failed = CloseRecorder("failed", error=ValueError("first close failed"))
    also_failed = CloseRecorder("also_failed", error=OSError("second close failed"))
    succeeded = CloseRecorder("succeeded")
    _register(registry, "failed", failed)
    _register(registry, "also_failed", also_failed)
    _register(registry, "succeeded", succeeded)

    with pytest.raises(ExceptionGroup) as exc_info:
        await registry.close_async()

    assert registry.list_aliases() == []
    assert failed.closed
    assert also_failed.closed
    assert succeeded.closed
    assert [str(error) for error in exc_info.value.exceptions] == ["first close failed", "second close failed"]
    assert isinstance(exc_info.value.exceptions[0], ValueError)
    assert isinstance(exc_info.value.exceptions[1], OSError)
    assert exc_info.value.exceptions[0].__notes__ == ["Connector alias: failed"]
    assert exc_info.value.exceptions[1].__notes__ == ["Connector alias: also_failed"]

    await registry.close_async()
    replacement = CloseRecorder("replacement")
    with pytest.raises(RuntimeError, match="closed"):
        _register(registry, "failed", replacement)
    with pytest.raises(RuntimeError, match="closed"):
        await registry.connect_async("data.csv", alias="data")
    assert not replacement.closed


async def test_context_closes_owned_connectors_on_error() -> None:
    connector = CloseRecorder("connector")

    with pytest.raises(RuntimeError, match="failed inside context"):
        async with DataConnectorRegistry() as registry:
            _register(registry, "connector", connector)
            raise RuntimeError("failed inside context")

    assert connector.closed


async def test_close_all_finishes_cleanup_before_propagating_cancellation() -> None:
    registry = DataConnectorRegistry()
    first = CloseRecorder("first")
    first.release.clear()
    second = CloseRecorder("second")
    _register(registry, "first", first)
    _register(registry, "second", second)

    task = asyncio.create_task(registry.close_async())
    await first.started.wait()
    assert registry.list_aliases() == []

    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    first.release.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert first.closed
    assert second.closed


async def test_remove_reserves_alias_until_cleanup_finishes() -> None:
    registry = DataConnectorRegistry()
    connector = CloseRecorder("connector")
    connector.release.clear()
    _register(registry, "connector", connector)

    task = asyncio.create_task(registry.remove_async("connector"))
    await connector.started.wait()
    replacement = CloseRecorder("replacement")
    with pytest.raises(ValueError, match="already registered"):
        _register(registry, "connector", replacement)
    task.cancel()
    connector.release.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert "connector" not in registry
    assert connector.closed
    _register(registry, "connector", replacement)
    assert registry.connection_status("connector") == "connected"
    await registry.close_async()


@pytest.mark.parametrize("alias", ["", " ", " sales", "sales "])
async def test_alias_validation(alias: str) -> None:
    async with DataConnectorRegistry() as registry:
        with pytest.raises(ValueError, match="Alias"):
            _register(registry, alias, CloseRecorder("test"))
        with pytest.raises(ValueError, match="Alias"):
            await registry.connect_async("data.csv", alias=alias)


async def test_shutdown_waits_for_pending_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = DataConnectorRegistry()
    started, release = asyncio.Event(), asyncio.Event()
    connector = CloseRecorder("pending")
    connector.release.clear()

    async def open_source(*args: object, **kwargs: object) -> CloseRecorder:
        started.set()
        await release.wait()
        return connector

    monkeypatch.setattr("tabulaflow.data.registry.open_source_async", open_source)
    opening = asyncio.create_task(registry.connect_async("sales.csv", alias="sales"))
    await started.wait()
    closing = asyncio.create_task(registry.close_async())
    asyncio.get_running_loop().call_soon(release.set)
    await connector.started.wait()
    assert not closing.done()
    connector.release.set()
    await closing
    assert connector.closed
    with pytest.raises(RuntimeError, match="closed"):
        await opening


async def test_duplicate_connect_never_opens_second_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    connector = CloseRecorder("sales")

    async def open_source(*args: object, **kwargs: object) -> CloseRecorder:
        assert not started.is_set()
        started.set()
        await release.wait()
        return connector

    monkeypatch.setattr("tabulaflow.data.registry.open_source_async", open_source)
    async with DataConnectorRegistry() as registry:
        task = asyncio.create_task(registry.connect_async("sales.csv", alias="sales"))
        await started.wait()
        with pytest.raises(ValueError, match="already registered"):
            await registry.connect_async("sales.csv", alias="sales")
        release.set()
        assert await task is cast(DataConnector, connector)
