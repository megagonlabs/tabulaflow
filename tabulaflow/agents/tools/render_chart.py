"""Tool that renders a Vega-Lite chart from a query result as a chart artifact."""

from __future__ import annotations

import json
from typing import ClassVar

from pydantic_ai import Tool

from tabulaflow.output.charts import (
    ChartSpecError,
    chart_type_label,
    validate_chart_spec,
)
from tabulaflow.output.resolver import OutputResolver
from tabulaflow.output.store import OutputStore, ArtifactSourceNotApplicable, ArtifactSourceResolutionError


def _validate_source_id(source_id: str) -> None:
    if source_id.startswith("S"):
        return
    raise ValueError(f"source_id must start with 'S', got {source_id!r}")


class RenderChartTool:
    """Create a standalone chart artifact from a result or family source.

    Validates the spec against the source DataFrame(s) and stores it as a citable
    clean chart ``ArtifactSpec``.
    """

    name: ClassVar = "render_chart"

    def __init__(self, output_store: OutputStore | None = None) -> None:
        self._output_store = output_store or OutputStore()

    async def __call__(self, source_id: str, *, vegalite_spec: str) -> str:
        """Create a Vega-Lite chart from a result or result-lookup source source.

        Accepts any Vega-Lite spec — single or multi-view: bar, line, point,
        area, arc/pie, heatmap, stacked/grouped bars via a color encoding,
        faceting, transforms, etc. Simple x/y charts preview in the terminal;
        richer charts open in the browser at full fidelity.

        Specs may bind inputs (e.g. a range slider via ``params``/``bind``) or
        selections for interactive filtering and zoom in the browser.

        A dark theme is applied by the viewer, so leave colors unset unless the
        user asked for specific ones.

        For stable categorical colors across parameter selections, set the
        complete ordered category list in ``color.scale.domain``.

        In a layered spec where any layer is colored by a field, every layer
        must declare a color: ``{"datum": "<series name>"}`` gives an overlay
        (e.g. a total line) its own legend entry and palette color;
        ``{"value": "<css color>"}`` sets a fixed color.

        Example spec:
            {"mark": "bar", "encoding": {"x": {"field": "status", "type": "nominal"}, "y": {"field": "count", "type": "quantitative"}}, "title": "Schools by Status"}

        Returns the new chart id (``CHART1``, ``CHART2``, …) to cite in the answer.

        Args:
            source_id: Output-store source ID, such as ``"S1"``.
            vegalite_spec: A Vega-Lite JSON specification string.
        """
        if not isinstance(source_id, str) or not source_id.strip():
            return "(error: source_id must be a non-empty string)"
        try:
            _validate_source_id(source_id)
        except ValueError as e:
            return f"(error: {e})"

        try:
            spec = json.loads(vegalite_spec)
        except (json.JSONDecodeError, TypeError) as e:
            return f"(error: invalid JSON — {e})"

        if not isinstance(spec, dict):
            return "(error: spec must be a JSON object)"

        try:
            payload = await OutputResolver(self._output_store).resolve_artifact_source(source_id)
        except KeyError:
            return f"(error: unknown source_id {source_id!r})"
        except (ArtifactSourceNotApplicable, ArtifactSourceResolutionError) as e:
            return f"(error: {e})"
        if payload.df is None:
            return f"(error: query {source_id} returned no data)"

        try:
            validate_chart_spec(spec, {source_id: payload.df})
        except ChartSpecError as e:
            return f"(error: {e})"

        label = chart_type_label(spec)
        chart = self._output_store.add_chart_artifact(source_id, spec)
        chart_id = chart.id
        return f"{label} {chart_id} created from {source_id} — {len(payload.df):,} rows"

    def as_pydantic_ai_tool(self) -> Tool:
        return Tool(self.__call__, name=self.name)
