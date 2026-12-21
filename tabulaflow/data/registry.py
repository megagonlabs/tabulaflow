"""Registered data sources and their live connections."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Literal, Self, TypeAlias

from tabulaflow.data.catalog import DEFAULT_DATA_SOURCE_DEFINITIONS, DataSourceDefinition
from tabulaflow.data.config import DataSourceConnectorConfigs
from tabulaflow.data.connect import CatalogLookupError, open_source_async
from tabulaflow.data.protocols import DataConnector, validate_global_id
from tabulaflow.data.source import (
    DataSource,
    ManualReconnect,
    RegistrationStore,
    SavedSource,
    parse_source,
    source_for_storage,
)

ConnectionStatus: TypeAlias = Literal["connected", "disconnected", "manual_reconnect_required"]


class UnknownSourceError(ValueError):
    """No source has been registered under this alias."""


class SourceUnavailableError(RuntimeError):
    """A registered source could not be connected."""


@dataclass
class _Entry:
    registration: SavedSource | None = None
    connector: DataConnector | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class DataConnectorRegistry:
    """Own connections and optionally restore saved aliases without opening them.

    Args:
        definitions: Curated sources available by catalog identifier.
        configs: Connection policies for each backend.
        data_dir: Directory for temporary file-loader caches, or None for system temporary storage.
        registration_store: Optional persistence for references created by ``connect_async``.
    """

    def __init__(
        self,
        *,
        definitions: Sequence[DataSourceDefinition] = DEFAULT_DATA_SOURCE_DEFINITIONS,
        configs: DataSourceConnectorConfigs | None = None,
        data_dir: Path | None = None,
        registration_store: RegistrationStore | None = None,
    ) -> None:
        self.definitions = tuple(definitions)
        self._configs = configs
        self._data_dir = data_dir
        self._busy: set[str] = set()
        self._idle = asyncio.Event()
        self._idle.set()
        self._closing: asyncio.Task[None] | None = None
        self._store = registration_store
        self._entries: dict[str, _Entry] = {}
        if registration_store is not None:
            for alias, source in registration_store.list_registrations().items():
                self._check_alias(alias)
                self._entries[alias] = _Entry(registration=source)

    async def __aenter__(self) -> Self:
        self._ensure_open()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.close_async()

    def __contains__(self, alias: object) -> bool:
        """Check for a registration without opening it."""
        return alias in self._entries

    def list_aliases(self) -> list[str]:
        """List registered aliases without accessing sources."""
        return list(self._entries)

    def connection_status(self, alias: str) -> ConnectionStatus:
        """Inspect the current state without probing external availability.

        Returns:
            ``connected`` for a live connector, ``disconnected`` if the registry
            can try reopening it, or ``manual_reconnect_required`` if the user
            must supply connection details again.

        Raises:
            UnknownSourceError: The alias is not registered.
        """
        entry = self._entry(alias)
        if entry.connector is not None:
            return "connected"
        if isinstance(entry.registration, ManualReconnect):
            return "manual_reconnect_required"
        return "disconnected"

    def _ensure_open(self) -> None:
        if self._closing is not None:
            raise RuntimeError("Registry is closed")

    @contextmanager
    def _reserve(self, alias: str) -> Iterator[None]:
        self._busy.add(alias)
        self._idle.clear()
        try:
            yield
        finally:
            self._busy.remove(alias)
            if not self._busy:
                self._idle.set()

    def _entry(self, alias: str) -> _Entry:
        self._ensure_open()
        if alias not in self._entries:
            raise UnknownSourceError(f"Unknown connector alias: {alias}")
        return self._entries[alias]

    def get_connected(self, alias: str) -> DataConnector | None:
        """Return a live connector or None for a registered but inactive source.

        Raises:
            UnknownSourceError: The alias is not registered.
        """
        return self._entry(alias).connector

    def _check_alias(self, alias: str) -> None:
        self._ensure_open()
        if not isinstance(alias, str) or not alias or alias != alias.strip():
            raise ValueError("Alias must be nonempty without surrounding whitespace")
        if alias in self or alias in self._busy:
            raise ValueError(f"Connector alias already registered: {alias}")

    def register(self, connector: DataConnector, *, alias: str) -> None:
        """Take ownership of a runtime-only connector."""
        self._check_alias(alias)
        validate_global_id(connector.global_id)
        self._entries[alias] = _Entry(connector=connector)

    async def _open(self, alias: str, source: DataSource) -> DataConnector:
        return await open_source_async(
            source,
            display_name=alias,
            definitions=self.definitions,
            data_dir=self._data_dir,
            read_only=True,
            configs=self._configs,
        )

    async def connect_async(self, source: str | Sequence[str], *, alias: str) -> DataConnector:
        """Open a read-only external source and commit its registration on success."""
        self._check_alias(alias)
        parsed = parse_source(source, definitions=self.definitions)
        with self._reserve(alias):
            connector = await self._open(alias, parsed)
            try:
                self._ensure_open()
                validate_global_id(connector.global_id)
                registration = None
                if self._store is not None:
                    registration = source_for_storage(parsed)
                    self._store.add_registration(alias, registration)
                self._entries[alias] = _Entry(registration, connector)
                return connector
            except BaseException:
                await connector.close_async()
                raise

    async def resolve_async(self, alias: str) -> DataConnector:
        """Return the live connector or open it on first use.

        Raises:
            UnknownSourceError: The alias is not registered.
            SourceUnavailableError: The source cannot be reopened.
        """
        entry = self._entry(alias)
        async with entry.lock:
            if self._entries.get(alias) is not entry:
                raise SourceUnavailableError(f"Source {alias!r} was disconnected.")
            if entry.connector is not None:
                return entry.connector
            assert entry.registration is not None
            with self._reserve(alias):
                connector = await self._reopen(alias, entry.registration)
                if self._entries.get(alias) is not entry:
                    await connector.close_async()
                    raise SourceUnavailableError(f"Source {alias!r} was disconnected.")
                entry.connector = connector
                return connector

    async def _reopen(self, alias: str, registration: SavedSource) -> DataConnector:
        if isinstance(registration, ManualReconnect):
            raise SourceUnavailableError(
                f"Source {alias!r} requires reconnection. Remove it and reconnect with the original URL."
            )
        try:
            return await self._open(alias, registration)
        except CatalogLookupError as exc:
            raise SourceUnavailableError(str(exc)) from None
        except FileNotFoundError:
            raise SourceUnavailableError(f"Source {alias!r} is unavailable: the source file was not found.") from None
        except ModuleNotFoundError:
            raise SourceUnavailableError(
                f"Source {alias!r} is unavailable: a required dependency is missing."
            ) from None
        except Exception:
            raise SourceUnavailableError(
                f"Source {alias!r} is unavailable. Check the source or remove and reconnect it."
            ) from None

    async def remove_async(self, alias: str) -> bool:
        """Forget the registration and close its connector without deleting source data.

        Returns:
            True if the alias was registered, False otherwise.
        """
        self._ensure_open()
        entry = self._entries.get(alias)
        if entry is None:
            return False
        if self._store is not None and entry.registration is not None:
            self._store.remove_registration(alias)
        del self._entries[alias]
        if entry.connector is not None:
            with self._reserve(alias):
                await _finish_on_cancel(asyncio.create_task(entry.connector.close_async()))
        return True

    async def close_async(self) -> None:
        """Close all connections without forgetting saved registrations.

        Repeated calls are safe. Create a new registry to resume using the sources.
        """
        if self._closing is not None:
            if not self._closing.done():
                await _finish_on_cancel(self._closing)
            return
        entries = self._entries
        self._entries = {}

        async def close_all() -> None:
            await self._idle.wait()
            errors: list[Exception] = []
            for alias, entry in entries.items():
                connector = entry.connector
                if connector is None:
                    continue
                try:
                    await connector.close_async()
                except Exception as exc:
                    exc.add_note(f"Connector alias: {alias}")
                    errors.append(exc)
            if errors:
                raise ExceptionGroup("Failed to close data connectors", errors)

        self._closing = asyncio.create_task(close_all())
        await _finish_on_cancel(self._closing)


async def _finish_on_cancel(task: asyncio.Task[None]) -> None:
    """Finish an async cleanup operation before propagating cancellation."""
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError as cancelled:
        try:
            await task
        except Exception as exc:
            raise cancelled from exc
        raise
