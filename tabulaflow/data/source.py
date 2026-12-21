"""Structured data sources and their safe, durable references."""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal, Protocol, TypeAlias
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from tabulaflow.data.catalog import (
    DEFAULT_DATA_SOURCE_DEFINITIONS,
    DataSourceDefinition,
    resolve_data_source_definition,
)


def _can_save_url(source: str) -> bool:
    from tabulaflow.data.loaders.huggingface import is_hf_dataset_url

    url = urlsplit(source)
    if not url.hostname or url.username is not None or url.query or url.fragment:
        return False
    if is_hf_dataset_url(source) and url.scheme == "https" and ";" not in url.path:
        return True
    return (
        url.scheme.split("+")[0] in {"postgres", "postgresql", "mysql", "neo4j", "bolt"}
        and re.fullmatch(r"/?[\w.-]*", url.path) is not None
    )


class _Source(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class FileSource(_Source):
    """One or more absolute paths to original source files."""

    kind: Literal["files"] = "files"
    paths: tuple[str, ...] = Field(min_length=1)

    @field_validator("paths")
    @classmethod
    def validate_paths(cls, paths: tuple[str, ...]) -> tuple[str, ...]:
        if any(not Path(path).is_absolute() or "://" in path for path in paths):
            raise ValueError("Expected absolute file paths")
        return paths


class CatalogSource(_Source):
    """A stable identifier in the configured source catalog."""

    kind: Literal["catalog"] = "catalog"
    catalog_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_/-]*$")


class URLSource(_Source):
    """A URL that is safe to retain across sessions."""

    kind: Literal["url"] = "url"
    url: str

    @field_validator("url")
    @classmethod
    def validate_url(cls, url: str) -> str:
        if not _can_save_url(url):
            raise ValueError("Invalid source URL")
        return url


@dataclass(frozen=True)
class TransientURL:
    """A potentially sensitive URL used only while opening a connection."""

    url: str = field(repr=False)


class ManualReconnect(_Source):
    """Remember the alias but no connection details."""

    kind: Literal["manual"] = "manual"


DataSource: TypeAlias = FileSource | CatalogSource | URLSource | TransientURL
SavedSource: TypeAlias = Annotated[
    FileSource | CatalogSource | URLSource | ManualReconnect, Field(discriminator="kind")
]


def source_for_storage(source: DataSource) -> SavedSource:
    """Never pass transient connection details to a registration store."""
    if not isinstance(source, TransientURL):
        return source
    try:
        return URLSource(url=source.url)
    except ValidationError:
        return ManualReconnect()


def parse_locator(locator: str) -> FileSource | TransientURL:
    """Interpret a concrete locator without consulting the catalog."""
    if "://" in locator:
        return TransientURL(locator)
    return FileSource(paths=(os.path.abspath(os.path.expanduser(locator)),))


def parse_source(
    source: str | Sequence[str], *, definitions: Sequence[DataSourceDefinition] = DEFAULT_DATA_SOURCE_DEFINITIONS
) -> DataSource:
    """Interpret user input without accessing the referenced data."""
    items = (source,) if isinstance(source, str) else tuple(source)
    if not items:
        raise ValueError("at least one data source is required")
    if len(items) == 1:
        item = items[0]
        definition = resolve_data_source_definition(item, definitions)
        if definition is not None:
            return CatalogSource(catalog_id=definition.id)
        return parse_locator(item)
    if any("://" in item for item in items):
        raise ValueError("multiple sources are supported only for local data files")
    return FileSource(paths=tuple(os.path.abspath(os.path.expanduser(item)) for item in items))


class RegistrationStore(Protocol):
    """Synchronous persistence for source references, independent of connection lifetime.

    Listing must not open sources. Adds must reject duplicate aliases. Each
    mutation must be atomic and leave existing state intact on failure.
    """

    def list_registrations(self) -> dict[str, SavedSource]: ...
    def add_registration(self, alias: str, registration: SavedSource) -> None: ...
    def remove_registration(self, alias: str) -> None: ...
