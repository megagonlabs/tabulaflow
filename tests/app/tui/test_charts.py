"""Tests for terminal (plotext) chart previews."""

from __future__ import annotations

import pandas as pd
import pytest

from tabulaflow.app.tui.charts import ChartNotRenderable, is_plotext_renderable, render_plotext

SIMPLE_BAR: dict[str, object] = {"mark": "bar", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}}


class TestIsPlotextRenderable:
    @pytest.mark.parametrize(
        "spec,expected",
        [
            (SIMPLE_BAR, True),
            ({"mark": "line", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}}, True),
            ({"mark": "point", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}}, True),
            # a constant color value (no field) keeps it a single series
            ({"mark": "bar", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}, "color": {"value": "#f00"}}}, True),
            # a grouping channel bound to a field reshapes it
            ({"mark": "bar", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}, "color": {"field": "c"}}}, False),
            ({"mark": "bar", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}, "facet": {"field": "c"}}}, False),
            # data-reshaping transform on an axis
            ({"mark": "bar", "encoding": {"x": {"field": "a"}, "y": {"field": "b", "aggregate": "sum"}}}, False),
            # an axis sort still previews (charted data is already ordered) -> renderable
            ({"mark": "bar", "encoding": {"x": {"field": "a", "sort": "-y"}, "y": {"field": "b"}}}, True),
            # top-level transform
            (
                {"mark": "bar", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}, "transform": [{"filter": "1"}]},
                False,
            ),
            # unsupported marks
            ({"mark": "arc", "encoding": {"theta": {"field": "a"}}}, False),
            ({"mark": "rect", "encoding": {"x": {"field": "a"}, "y": {"field": "b"}}}, False),
            # multi-view
            ({"layer": []}, False),
            ({"facet": {"field": "a"}, "spec": SIMPLE_BAR}, False),
            # missing axis field
            ({"mark": "bar", "encoding": {"x": {"field": "a"}}}, False),
            ({"mark": "bar"}, False),
        ],
    )
    def test_predicate(self, spec: dict[str, object], expected: bool) -> None:
        assert is_plotext_renderable(spec) is expected


class TestRenderPlotextDataTypes:
    """Categorical/temporal x must not crash plotext's numeric axis comparison."""

    def test_line_with_categorical_x_does_not_crash(self) -> None:
        # regression: a line over month-name strings raised
        # "'<' not supported between instances of 'str' and 'int'"
        df = pd.DataFrame({"month": ["Jan", "Feb", "Mar"], "sales": [10, 20, 15]})
        out = render_plotext("line", "month", "sales", "", df, console_width=60, console_height=18)
        assert isinstance(out, str) and out.strip()

    def test_scatter_with_categorical_x_does_not_crash(self) -> None:
        df = pd.DataFrame({"cat": ["a", "b", "c"], "val": [1.0, 2.5, 3.0]})
        out = render_plotext("scatter", "cat", "val", "", df, console_width=60, console_height=18)
        assert isinstance(out, str) and out.strip()

    def test_numeric_x_line_still_renders(self) -> None:
        df = pd.DataFrame({"x": [1, 2, 3], "y": [4, 5, 6]})
        out = render_plotext("line", "x", "y", "", df, console_width=60, console_height=18)
        assert isinstance(out, str) and out.strip()

    def test_horizontal_bar_numeric_x_categorical_y(self) -> None:
        # regression: a horizontal bar (measure on x, category on y) wrongly errored
        df = pd.DataFrame({"sales": [120, 80, 200], "product": ["Widget", "Gadget", "Gizmo"]})
        out = render_plotext("bar", "sales", "product", "", df, console_width=60, console_height=18)
        assert isinstance(out, str) and out.strip()

    def test_horizontal_bar_first_row_on_top(self) -> None:
        # the browser places the first data row at the top; plotext stacks bottom-up,
        # so the renderer reverses to match — the first row's label sits above the last
        df = pd.DataFrame({"score": [5, 1], "name": ["TOP", "BOTTOM"]})
        out = render_plotext("bar", "score", "name", "", df, console_width=60, console_height=14)
        assert out.index("TOP") < out.index("BOTTOM")

    def test_nullable_numeric_column_recognized_as_measure(self) -> None:
        # an Int64 column with a NULL is still the measure (dtype-based classification)
        df = pd.DataFrame({"cat": ["a", "b", "c"], "val": pd.array([1, 2, None], dtype="Int64")})
        out = render_plotext("bar", "cat", "val", "", df, console_width=50, console_height=10)
        assert isinstance(out, str) and out.strip()

    def test_non_finite_measure_dropped_not_crash(self) -> None:
        # inf/NaN measures break plotext; they must be dropped, not crash
        df = pd.DataFrame({"x": [1, 2, 3, 4], "y": [1.0, float("inf"), float("nan"), 4.0]})
        out = render_plotext("line", "x", "y", "", df, console_width=50, console_height=10)
        assert isinstance(out, str) and out.strip()

    def test_field_resolved_case_insensitively(self) -> None:
        df = pd.DataFrame({"Month": ["Jan", "Feb"], "Sales": [10, 20]})
        out = render_plotext("bar", "month", "sales", "", df, console_width=50, console_height=10)
        assert isinstance(out, str) and out.strip()

    def test_missing_field_not_renderable(self) -> None:
        df = pd.DataFrame({"x": ["a"], "y": [1]})
        with pytest.raises(ChartNotRenderable):
            render_plotext("bar", "x", "nope", "", df, console_width=50, console_height=10)

    def test_empty_dataframe_not_renderable(self) -> None:
        df = pd.DataFrame({"x": [], "y": []})
        with pytest.raises(ChartNotRenderable):
            render_plotext("bar", "x", "y", "", df, console_width=50, console_height=10)

    def test_too_many_bars_not_renderable(self) -> None:
        # a terminal can't legibly show dozens of bars -> caller shows the card
        df = pd.DataFrame({"cat": [f"c{i}" for i in range(60)], "val": list(range(60))})
        with pytest.raises(ChartNotRenderable):
            render_plotext("bar", "cat", "val", "", df, console_width=60, console_height=14)

    def test_unsupported_mark_not_renderable(self) -> None:
        df = pd.DataFrame({"x": [1, 2], "y": [3, 4]})
        with pytest.raises(ChartNotRenderable):
            render_plotext("area", "x", "y", "", df, console_width=50, console_height=10)

    def test_line_with_non_numeric_y_not_renderable(self) -> None:
        # no numeric measure axis -> caller degrades to the browser card
        df = pd.DataFrame({"x": [1, 2], "y": ["a", "b"]})
        with pytest.raises(ChartNotRenderable):
            render_plotext("line", "x", "y", "", df, console_width=60, console_height=18)

    def test_bar_with_both_axes_categorical_not_renderable(self) -> None:
        df = pd.DataFrame({"x": ["a", "b"], "y": ["c", "d"]})
        with pytest.raises(ChartNotRenderable):
            render_plotext("bar", "x", "y", "", df, console_width=60, console_height=18)


class TestBuildChartFallback:
    def test_both_categorical_bar_degrades_to_card(self) -> None:
        # ChartNotRenderable from render_plotext must surface as the browser card,
        # not a red "Chart error" line.
        from rich.panel import Panel

        from tabulaflow.app.tui.rendering import build_chart

        df = pd.DataFrame({"x": ["a", "b"], "y": ["c", "d"]})
        spec: dict[str, object] = {"mark": "bar", "encoding": {"x": {"field": "x"}, "y": {"field": "y"}}}
        assert isinstance(build_chart(df, spec, width=60), Panel)

    def test_too_many_bars_degrades_to_card(self) -> None:
        from rich.panel import Panel

        from tabulaflow.app.tui.rendering import build_chart

        df = pd.DataFrame({"cat": [f"c{i}" for i in range(60)], "val": list(range(60))})
        spec: dict[str, object] = {"mark": "bar", "encoding": {"x": {"field": "cat"}, "y": {"field": "val"}}}
        assert isinstance(build_chart(df, spec, width=60), Panel)
