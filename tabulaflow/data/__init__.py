"""Connectors, registries, schema services, and external-data loaders."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tabulaflow.data.config import (
        DataSourceConnectorConfigs,
        Neo4jConnectorConfig,
        SPARQLConnectorConfig,
        SQLConnectorConfig,
    )
    from tabulaflow.data.neo4j import Neo4jConnector
    from tabulaflow.data.protocols import DataConnector
    from tabulaflow.data.registry import (
        ConnectionStatus,
        DataConnectorRegistry,
        SourceUnavailableError,
        UnknownSourceError,
    )
    from tabulaflow.data.sparql import SPARQLConnector
    from tabulaflow.data.catalog import (
        DEFAULT_DATA_SOURCE_DEFINITIONS,
        DataSourceDefinition,
        resolve_data_source_definition,
    )
    from tabulaflow.data.connect import connect_data_source_async
    from tabulaflow.data.sql import SQLConnector, TableWriteMode

_LAZY_EXPORTS = {
    "DataConnector": ("tabulaflow.data.protocols", "DataConnector"),
    "ConnectionStatus": ("tabulaflow.data.registry", "ConnectionStatus"),
    "DataConnectorRegistry": ("tabulaflow.data.registry", "DataConnectorRegistry"),
    "SourceUnavailableError": ("tabulaflow.data.registry", "SourceUnavailableError"),
    "UnknownSourceError": ("tabulaflow.data.registry", "UnknownSourceError"),
    "DataSourceDefinition": ("tabulaflow.data.catalog", "DataSourceDefinition"),
    "DEFAULT_DATA_SOURCE_DEFINITIONS": ("tabulaflow.data.catalog", "DEFAULT_DATA_SOURCE_DEFINITIONS"),
    "Neo4jConnector": ("tabulaflow.data.neo4j", "Neo4jConnector"),
    "Neo4jConnectorConfig": ("tabulaflow.data.config", "Neo4jConnectorConfig"),
    "DataSourceConnectorConfigs": ("tabulaflow.data.config", "DataSourceConnectorConfigs"),
    "SPARQLConnector": ("tabulaflow.data.sparql", "SPARQLConnector"),
    "SPARQLConnectorConfig": ("tabulaflow.data.config", "SPARQLConnectorConfig"),
    "SQLConnector": ("tabulaflow.data.sql", "SQLConnector"),
    "SQLConnectorConfig": ("tabulaflow.data.config", "SQLConnectorConfig"),
    "TableWriteMode": ("tabulaflow.data.sql", "TableWriteMode"),
    "connect_data_source_async": ("tabulaflow.data.connect", "connect_data_source_async"),
    "resolve_data_source_definition": ("tabulaflow.data.catalog", "resolve_data_source_definition"),
}

__all__ = [
    "DataConnector",
    "ConnectionStatus",
    "DataConnectorRegistry",
    "SourceUnavailableError",
    "UnknownSourceError",
    "DataSourceDefinition",
    "DEFAULT_DATA_SOURCE_DEFINITIONS",
    "Neo4jConnector",
    "Neo4jConnectorConfig",
    "DataSourceConnectorConfigs",
    "SPARQLConnector",
    "SPARQLConnectorConfig",
    "SQLConnector",
    "SQLConnectorConfig",
    "TableWriteMode",
    "connect_data_source_async",
    "resolve_data_source_definition",
]


def __getattr__(name: str) -> Any:
    if name not in _LAZY_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = _LAZY_EXPORTS[name]
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *_LAZY_EXPORTS})
