"""Tests for chart specs, type labels, and browser-pane chart payloads."""

from __future__ import annotations

import json
from typing import Any, cast

import pandas as pd
import pytest

from tabulaflow.app.pane.charts import _add_line_hover, build_chart_data
from tabulaflow.output.specs import ChartArtifactSpec, ChoiceOption, ChoiceParameter
from tabulaflow.core import ExecResult
from tabulaflow.output.charts import chart_type_label, validate_chart_spec
from tabulaflow.output.store import OutputStore
from tabulaflow.agents.tools.render_chart import RenderChartTool

SIMPLE_BAR: dict[str, object] = {"mark": "bar", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}}


def test_validate_chart_spec_accepts_matching_fields() -> None:
    validate_chart_spec(SIMPLE_BAR, {"S1": pd.DataFrame({"a": [1], "b": [2]})})


def test_validate_chart_spec_checks_source_fields_when_transform_present() -> None:
    spec = {
        "transform": [{"calculate": "datum.b * 2", "as": "derived"}],
        "mark": "bar",
        "encoding": {"x": {"field": "missing"}, "y": {"field": "derived"}},
    }

    with pytest.raises(ValueError, match="missing"):
        validate_chart_spec(spec, {"S1": pd.DataFrame({"a": [1], "b": [2]})})


def test_validate_chart_spec_rejects_duplicate_column_names() -> None:
    df = pd.DataFrame([[1, 2]], columns=["value", "value"])

    with pytest.raises(ValueError, match="duplicate column name"):
        validate_chart_spec({"mark": "bar", "encoding": {"x": {"field": "value"}}}, {"S1": df})


def _chart_artifact(output_store: OutputStore, chart_id: str) -> ChartArtifactSpec:
    artifact = output_store.get_artifact(chart_id)
    assert isinstance(artifact, ChartArtifactSpec)
    return artifact


class TestChartTypeLabel:
    @pytest.mark.parametrize(
        "spec,label",
        [
            ({"mark": "bar"}, "Bar chart"),
            ({"mark": {"type": "line"}}, "Line chart"),
            ({"mark": "arc"}, "Pie chart"),
            ({"mark": "rect"}, "Heatmap"),
            ({"layer": []}, "Composite chart"),
            ({"facet": {"field": "a"}, "spec": {}}, "Faceted chart"),
            ({"mark": "somethingelse"}, "Chart"),
        ],
    )
    def test_label(self, spec: dict[str, object], label: str) -> None:
        assert chart_type_label(spec) == label


class TestBuildChartData:
    def _chart(self, df: pd.DataFrame, spec: dict[str, object]) -> dict[str, Any]:
        return cast(dict[str, Any], build_chart_data(df, spec)["chart"])

    def test_chart_spec_is_not_server_themed(self) -> None:
        chart = self._chart(pd.DataFrame({"a": ["x"], "b": [1]}), SIMPLE_BAR)
        spec = chart["spec"]
        assert "config" not in spec

    def test_user_config_is_preserved(self) -> None:
        spec: dict[str, object] = {
            "mark": "bar",
            "encoding": {"x": {"field": "a"}, "y": {"field": "b"}},
            "config": {"axis": {"labelFontSize": 16}},
        }
        out = self._chart(pd.DataFrame({"a": ["x"], "b": [1]}), spec)["spec"]
        assert out["config"] == {"axis": {"labelFontSize": 16}}

    def test_field_case_normalized(self) -> None:
        df = pd.DataFrame({"status": ["x"], "count": [1]})
        spec: dict[str, object] = {"mark": "bar", "encoding": {"x": {"field": "STATUS"}, "y": {"field": "Count"}}}
        out = self._chart(df, spec)["spec"]
        assert out["encoding"]["x"]["field"] == "status"
        assert out["encoding"]["y"]["field"] == "count"

    def test_source_fields_are_available_to_transform_expressions(self) -> None:
        df = pd.DataFrame({"country": ["India"], "population": [1_326_093_247]})
        spec: dict[str, object] = {
            "transform": [{"calculate": "datum.population / 1000000", "as": "population_millions"}],
            "mark": "bar",
            "encoding": {
                "y": {"field": "country"},
                "x": {"field": "population_millions"},
            },
        }

        chart = cast(
            dict[str, Any],
            build_chart_data(
                df,
                spec,
                columns=[
                    {"title": "country", "field": "c0", "role": "text"},
                    {"title": "population", "field": "c1", "role": "number"},
                ],
            )["chart"],
        )

        assert chart["spec"]["transform"] == spec["transform"]
        assert chart["spec"]["encoding"]["y"]["field"] == "c0"
        assert chart["spec"]["encoding"]["x"]["field"] == "population_millions"

    def test_user_color_overrides_theme(self) -> None:
        df = pd.DataFrame({"a": ["x"], "b": [1]})
        spec = {"mark": {"type": "bar", "color": "#e11d48"}, "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}}
        assert self._chart(df, spec)["spec"]["mark"]["color"] == "#e11d48"

    def test_unit_spec_gets_responsive_width(self) -> None:
        chart = self._chart(pd.DataFrame({"a": ["x"], "b": [1]}), SIMPLE_BAR)
        assert chart["spec"]["width"] == "container"
        assert chart["spec"]["height"] == "container"
        assert chart["wrapClass"] == "fill"

    def test_explicit_chart_height_uses_content_sizing(self) -> None:
        spec = {**SIMPLE_BAR, "width": 800, "height": 150}
        chart = self._chart(pd.DataFrame({"a": ["x"], "b": [1]}), spec)
        assert chart["spec"]["width"] == "container"
        assert chart["spec"]["height"] == 150
        assert chart["wrapClass"] == "content"

    def test_facet_channel_not_forced_width(self) -> None:
        df = pd.DataFrame({"a": ["x"], "b": [1], "c": ["g"]})
        spec: dict[str, object] = {
            "mark": "bar",
            "encoding": {"x": {"field": "a"}, "y": {"field": "b"}, "facet": {"field": "c"}},
        }
        assert "width" not in self._chart(df, spec)["spec"]

    def test_layer_spec_gets_container_sizing(self) -> None:
        # layer shares one plotting area, so it fills the card (unlike facet/concat)
        df = pd.DataFrame({"a": ["x", "y"], "b": [1, 2]})
        spec: dict[str, object] = {
            "encoding": {"x": {"field": "a"}},
            "layer": [
                {"mark": "line", "encoding": {"y": {"field": "b"}}},
                {"mark": "point", "encoding": {"y": {"field": "b"}}},
            ],
        }
        assert self._chart(df, spec)["spec"]["width"] == "container"


class TestAutoLineHover:
    def test_plain_line_gets_hover_layer(self) -> None:
        spec: dict[str, object] = {"mark": "line", "encoding": {"x": {"field": "m"}, "y": {"field": "r"}}, "title": "T"}
        out = _add_line_hover(spec)
        assert out is not spec
        assert out["title"] == "T"  # top-level keys carried to the wrapper
        assert out["encoding"] == {"x": {"field": "m"}}  # shared x lifted up
        assert "layer" in out
        blob = json.dumps(out)
        assert '"on": "pointerover"' in blob and '"nearest": true' in blob and '"fields": ["m"]' in blob

    def test_line_with_dict_mark_wrapped(self) -> None:
        spec: dict[str, object] = {
            "mark": {"type": "line", "point": True},
            "encoding": {"x": {"field": "m"}, "y": {"field": "r"}},
        }
        assert "layer" in _add_line_hover(spec)

    @pytest.mark.parametrize(
        "spec",
        [
            # multi-series — grouping channel makes nearest-by-x ambiguous
            {"mark": "line", "encoding": {"x": {"field": "m"}, "y": {"field": "r"}, "color": {"field": "g"}}},
            {"mark": "bar", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}},  # not a line
            {"layer": [{"mark": "line", "encoding": {"x": {"field": "m"}, "y": {"field": "r"}}}]},  # already layered
            {"mark": "line", "encoding": {"x": {"field": "m"}, "y": {"field": "r"}}, "transform": [{"filter": "1"}]},
            {"mark": "line", "encoding": {"x": {"field": "m"}}},  # missing y
        ],
    )
    def test_richer_specs_left_untouched(self, spec: dict[str, object]) -> None:
        assert _add_line_hover(spec) is spec


async def _output_store_with(df: pd.DataFrame) -> OutputStore:
    output_store = OutputStore()
    await output_store.add_fixed_artifact_source("db", "duckdb", "SELECT 1", ExecResult(df=df))
    return output_store


class TestRenderChartTool:
    async def test_source_id_required(self) -> None:
        output_store = await _output_store_with(pd.DataFrame({"a": ["x"], "b": [1]}))
        spec = {"mark": "bar", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}}
        msg = await RenderChartTool(output_store=output_store)(source_id="", vegalite_spec=json.dumps(spec))
        assert "source_id must be a non-empty string" in msg

    async def test_simple_bar_creates_chart(self) -> None:
        output_store = await _output_store_with(pd.DataFrame({"a": ["x", "y"], "b": [1, 2]}))
        spec = {"mark": "bar", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}}
        msg = await RenderChartTool(output_store=output_store)(source_id="S1", vegalite_spec=json.dumps(spec))
        assert "Bar chart CHART1 created from S1" in msg
        assert _chart_artifact(output_store, "CHART1").source_id == "S1"
        assert _chart_artifact(output_store, "CHART1").spec == spec

    async def test_query_family_source_creates_chart(self) -> None:
        output_store = OutputStore()
        source = output_store.add_parameterized_artifact_source(
            "db",
            [
                ChoiceParameter(
                    id="ranking",
                    label="Ranking",
                    choices=[ChoiceOption(id="net", label="Net"), ChoiceOption(id="count", label="Count")],
                )
            ],
            "SELECT 1",
        )
        await output_store.cache_parameterized_result(
            source.id,
            "duckdb",
            {"ranking": "net"},
            "SELECT 'net' AS a, 1 AS b",
            ExecResult(df=pd.DataFrame({"a": ["net"], "b": [1]})),
        )
        await output_store.cache_parameterized_result(
            source.id,
            "duckdb",
            {"ranking": "count"},
            "SELECT 'count' AS a, 2 AS b",
            ExecResult(df=pd.DataFrame({"a": ["count"], "b": [2]})),
        )
        spec = {"mark": "bar", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}}

        msg = await RenderChartTool(output_store=output_store)(source_id="S1", vegalite_spec=json.dumps(spec))

        assert "Bar chart CHART1 created from S1 — 1 rows" in msg
        assert _chart_artifact(output_store, "CHART1").source_id == "S1"
        assert _chart_artifact(output_store, "CHART1").spec == spec

    async def test_query_family_validation_uses_default_selection(self) -> None:
        output_store = OutputStore()
        source = output_store.add_parameterized_artifact_source(
            "db",
            [
                ChoiceParameter(
                    id="ranking",
                    label="Ranking",
                    choices=[ChoiceOption(id="net", label="Net"), ChoiceOption(id="count", label="Count")],
                )
            ],
            "SELECT 1",
        )
        await output_store.cache_parameterized_result(
            source.id,
            "duckdb",
            {"ranking": "net"},
            "SELECT 'net' AS a",
            ExecResult(df=pd.DataFrame({"a": ["net"]})),
        )
        await output_store.cache_parameterized_result(
            source.id,
            "duckdb",
            {"ranking": "count"},
            "SELECT 2 AS c",
            ExecResult(df=pd.DataFrame({"c": [2]})),
        )
        spec = {"mark": "bar", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}}

        msg = await RenderChartTool(output_store=output_store)(source_id="S1", vegalite_spec=json.dumps(spec))

        assert "chart source validation failed for 1 issue(s)" in msg
        assert "S1 — field(s) not found: ['b']" in msg
        assert "['a', 'b']" not in msg
        with pytest.raises(KeyError):
            output_store.get_artifact("CHART1")

    async def test_rich_spec_creates_chart(self) -> None:
        output_store = await _output_store_with(pd.DataFrame({"a": ["x", "y"], "b": [1, 2], "c": ["g", "h"]}))
        spec = {"mark": "arc", "encoding": {"theta": {"field": "b"}, "color": {"field": "c"}}}
        msg = await RenderChartTool(output_store=output_store)(source_id="S1", vegalite_spec=json.dumps(spec))
        assert "CHART1 created" in msg
        assert _chart_artifact(output_store, "CHART1").spec == spec

    async def test_second_chart_gets_next_id(self) -> None:
        # two charts of the same record coexist — creating one never overwrites another
        output_store = await _output_store_with(pd.DataFrame({"a": ["x", "y"], "b": [1, 2]}))
        bar = {"mark": "bar", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}}
        line = {"mark": "line", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}}
        await RenderChartTool(output_store=output_store)(source_id="S1", vegalite_spec=json.dumps(bar))
        msg = await RenderChartTool(output_store=output_store)(source_id="S1", vegalite_spec=json.dumps(line))
        assert "CHART2 created" in msg
        assert _chart_artifact(output_store, "CHART1").spec == bar
        assert _chart_artifact(output_store, "CHART2").spec == line

    async def test_oversized_result_refused_without_creating(self) -> None:
        output_store = await _output_store_with(pd.DataFrame({"a": range(20_001), "b": range(20_001)}))
        spec = {"mark": "bar", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}}
        msg = await RenderChartTool(output_store=output_store)(source_id="S1", vegalite_spec=json.dumps(spec))
        assert "too large" in msg
        with pytest.raises(KeyError):
            output_store.get_artifact("CHART1")

    async def test_unknown_column_errors_without_creating(self) -> None:
        # an invalid field reference (typo) is blocked, not stored
        output_store = await _output_store_with(pd.DataFrame({"a": ["x"], "b": [1]}))
        spec = {"mark": "bar", "encoding": {"x": {"field": "nope"}, "y": {"field": "b"}}}
        msg = await RenderChartTool(output_store=output_store)(source_id="S1", vegalite_spec=json.dumps(spec))
        assert "not found" in msg and "nope" in msg
        with pytest.raises(KeyError):
            output_store.get_artifact("CHART1")

    async def test_rich_spec_bad_field_errors_without_creating(self) -> None:
        # browser-only specs are validated too: a bad color field is blocked
        output_store = await _output_store_with(pd.DataFrame({"a": ["x"], "b": [1], "c": ["g"]}))
        spec = {"mark": "arc", "encoding": {"theta": {"field": "b"}, "color": {"field": "nope"}}}
        msg = await RenderChartTool(output_store=output_store)(source_id="S1", vegalite_spec=json.dumps(spec))
        assert "not found" in msg
        with pytest.raises(KeyError):
            output_store.get_artifact("CHART1")

    async def test_nested_field_creates_chart(self) -> None:
        # a nested-struct reference (meta.country) resolves via its root column 'meta'
        output_store = await _output_store_with(pd.DataFrame({"meta": [{"country": "US"}], "b": [1]}))
        spec = {"mark": "bar", "encoding": {"x": {"field": "meta.country"}, "y": {"field": "b"}}}
        msg = await RenderChartTool(output_store=output_store)(source_id="S1", vegalite_spec=json.dumps(spec))
        assert "not found" not in msg
        assert _chart_artifact(output_store, "CHART1").spec == spec

    async def test_transform_derived_field_creates_chart(self) -> None:
        # 'derived' is created by the transform, not a source column — must not block
        output_store = await _output_store_with(pd.DataFrame({"a": ["x"], "b": [1]}))
        spec = {
            "transform": [{"calculate": "datum.b * 2", "as": "derived"}],
            "mark": "bar",
            "encoding": {"x": {"field": "a"}, "y": {"field": "derived"}},
        }
        msg = await RenderChartTool(output_store=output_store)(source_id="S1", vegalite_spec=json.dumps(spec))
        assert "not found" not in msg
        assert _chart_artifact(output_store, "CHART1").spec == spec
