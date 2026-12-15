"""App-level live turn helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tabulaflow.output.specs import OutputSpec, ParameterId
from tabulaflow.output.resolver import OutputResolver, ResolvedOutput
from tabulaflow.output.store import OutputStore

if TYPE_CHECKING:
    from tabulaflow.data.registry import DataConnectorRegistry


@dataclass(frozen=True)
class TurnOutput:
    """A turn's output bound to stored results and optional live data sources."""

    output: OutputSpec
    output_store: OutputStore
    registry: DataConnectorRegistry | None = None

    async def resolve(self, selection: Mapping[ParameterId, object] | None = None) -> ResolvedOutput:
        """Display stored defaults or query uncached values for a nonempty selection."""
        registry = self.registry if selection else None
        return await OutputResolver(self.output_store, registry=registry).resolve(self.output, selection)
