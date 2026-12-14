from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest
from rich.text import Text
from sqlalchemy.sql.functions import count as sql_count
from textual.app import App, ComposeResult
from textual.content import Content
from textual.style import Style
from textual.widgets import Tree

from tabulaflow.app.tui.screens.results import CellBrowserScreen, DataBrowserScreen
from tabulaflow.app.tui.screens.schema import ExplorerState, SchemaBrowserScreen, _browse_key
from tabulaflow.app.tui.theme import KEY_HINT, KEY_HINT_DIM
from tabulaflow.core import ErrorInfo, ExecResult, SQLColumnSchema, SQLTableSchema
from tabulaflow.data import DataConnectorRegistry, SQLConnector
from tabulaflow.data.config import SQLConnectorConfig


class ExplorerApp(App[None]):
    def __init__(self, registry: DataConnectorRegistry, state: ExplorerState) -> None:
        super().__init__()
        self.registry = registry
        self.state = state

    def compose(self) -> ComposeResult:
        yield SchemaBrowserScreen(registry=self.registry, state=self.state)


@pytest.fixture
async def connector() -> AsyncIterator[SQLConnector]:
    connector = await SQLConnector.from_url_async(
        "duckdb:///:memory:",
        read_only=False,
        config=SQLConnectorConfig(schema_cache_mode="off", sql_query_cache_mode="off"),
    )
    try:
        await connector.write_dataframe_async(pd.DataFrame({"value": range(75)}), "items")
        yield connector
    finally:
        await connector.close_async()


def make_app(connector: SQLConnector, state: ExplorerState | None = None) -> ExplorerApp:
    registry = DataConnectorRegistry()
    registry.register("data", connector)
    return ExplorerApp(registry, state or ExplorerState())


def table_node(screen: SchemaBrowserScreen, name: str = "items") -> Any:
    return next(
        node
        for node in screen._walk_nodes()
        if node.data is not None and node.data.kind == "table" and node.data.table_name == name
    )


async def wait_for_table_open(screen: SchemaBrowserScreen) -> None:
    assert screen._opening_table is not None
    await screen._opening_table[1].wait()


async def browse_table(screen: SchemaBrowserScreen, name: str | None = None) -> None:
    if name is not None:
        screen.query_one(Tree).select_node(table_node(screen, name))
    screen.action_browse_table()
    await wait_for_table_open(screen)


async def test_escape_cancels_slow_table_open(connector: SQLConnector) -> None:
    registry = DataConnectorRegistry()
    registry.register("data", connector)
    app: App[None] = App()
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def slow_query(*args: Any, **kwargs: Any) -> ExecResult:
        started.set()
        try:
            await asyncio.Event().wait()
            raise AssertionError("The first page should be cancelled")
        finally:
            cancelled.set()

    with patch.object(connector, "run_query_async", side_effect=slow_query) as query:
        async with app.run_test() as pilot:
            previous = app.screen
            explorer = SchemaBrowserScreen(registry=registry)
            await app.push_screen(explorer)
            explorer.query_one(Tree).select_node(table_node(explorer))
            await asyncio.wait_for(pilot.press("enter"), 5)
            await asyncio.wait_for(started.wait(), 5)
            assert "Loading table" in str(explorer._status.render())
            await pilot.press("enter")
            query.assert_awaited_once()
            await pilot.press("escape")
            await asyncio.wait_for(cancelled.wait(), 5)
            assert app.screen is previous


async def test_count_starts_on_browse_and_is_cached_across_reopening(connector: SQLConnector) -> None:
    state = ExplorerState()
    with patch.object(connector, "run_query_async", wraps=connector.run_query_async) as query:
        app = make_app(connector, state)
        async with app.run_test() as pilot:
            screen = app.query_one(SchemaBrowserScreen)
            node = table_node(screen)
            screen.query_one(Tree).select_node(node)
            await pilot.pause()
            assert "rows" not in str(screen._status.render())
            assert "Count rows" not in str(screen._hint.render())
            query.assert_not_called()
            await browse_table(screen)
            await app.workers.wait_for_complete()
            await pilot.press("escape")
            assert node.label.plain == "items  75 rows"
            assert "75 rows" in str(screen._status.render())
            assert "last counted" not in str(screen._status.render())
            assert connector.schema.tables[0].num_rows is None
            await browse_table(screen)
            await app.workers.wait_for_complete()
            await pilot.press("escape")
        async with make_app(connector, state).run_test() as reopened:
            screen = reopened.app.query_one(SchemaBrowserScreen)
            assert table_node(screen).label.plain == "items  75 rows"
        assert sum(isinstance(call.args[0].selected_columns[0], sql_count) for call in query.call_args_list) == 1


async def test_refresh_invalidates_count(connector: SQLConnector) -> None:
    app = make_app(connector)
    async with app.run_test() as pilot:
        screen = app.query_one(SchemaBrowserScreen)
        screen.query_one(Tree).select_node(table_node(screen))
        await browse_table(screen)
        await app.workers.wait_for_complete()
        await pilot.press("escape")
        await screen.action_refresh_schema()
        assert table_node(screen).label.plain == "items"


@pytest.mark.parametrize("total", [None, 75, 0, 3])
async def test_browser_shows_range_and_total(connector: SQLConnector, total: int | None) -> None:
    if total == 0:
        await connector.run_query_async("DELETE FROM items")
    elif total == 3:
        await connector.run_query_async("DELETE FROM items WHERE value >= 3")
    connector.schema.tables[0].num_rows = total
    app = make_app(connector)
    async with app.run_test() as pilot:
        screen = app.query_one(SchemaBrowserScreen)
        screen.query_one(Tree).select_node(table_node(screen))
        await pilot.pause()
        assert "Browse table" in str(screen._hint.render())
        await browse_table(screen)
        await app.workers.wait_for_complete()
        await pilot.pause()
        preview = app.screen
        assert isinstance(preview, DataBrowserScreen)
        assert preview._title == "data: main.items"
        status = str(preview._status.render())
        if total == 0:
            assert "No rows returned" in status
            assert "0 rows" not in status
        elif total == 3:
            assert "Rows 1–3 of 3 · 1 column" in status
        else:
            assert "Rows 1–50 of 75 · 1 column" in status
        hint = str(preview._hint.render())
        assert ("[/] Prev/Next page" in hint) == (total in (None, 75))
        assert "Open page in browser" in hint


async def test_cached_total_does_not_trigger_count(connector: SQLConnector) -> None:
    connector.schema.tables[0].num_rows = 75
    app = make_app(connector)
    with patch.object(connector, "run_query_async", wraps=connector.run_query_async) as query:
        async with app.run_test():
            screen = app.query_one(SchemaBrowserScreen)
            screen.query_one(Tree).select_node(table_node(screen))
            await browse_table(screen)
            await app.workers.wait_for_complete()
            preview = app.screen
            assert isinstance(preview, DataBrowserScreen)
            assert "Rows 1–50 of 75" in str(preview._status.render())
            query.assert_awaited_once()
            assert not isinstance(query.call_args.args[0].selected_columns[0], sql_count)


async def test_count_failure_does_not_disable_paging(connector: SQLConnector) -> None:
    app = make_app(connector)
    result = ExecResult(error=ErrorInfo(exc_type="TimeoutError", message="Timed out"))
    first_page = ExecResult(df=pd.DataFrame({"value": range(51)}))
    second_page = ExecResult(df=pd.DataFrame({"value": range(50, 75)}))
    with patch.object(connector, "run_query_async", new=AsyncMock(side_effect=[first_page, result, second_page])):
        async with app.run_test() as pilot:
            screen = app.query_one(SchemaBrowserScreen)
            screen.query_one(Tree).select_node(table_node(screen))
            await browse_table(screen)
            await app.workers.wait_for_complete()
            preview = app.screen
            assert isinstance(preview, DataBrowserScreen)
            assert "Rows 1–50 · 1 column" in str(preview._status.render())
            assert len(preview._df) == 50
            await pilot.press("]")
            await app.workers.wait_for_complete()
            assert "Rows 51–75 · 1 column" in str(preview._status.render())
            await pilot.press("escape")
            assert table_node(screen).label.plain == "items"
            assert "rows" not in str(screen._status.render())


@pytest.mark.parametrize("key", ["]", "escape"])
async def test_count_cancels_when_paging_or_closing(connector: SQLConnector, key: str) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    run_query = connector.run_query_async

    async def query(statement: Any, *args: Any, **kwargs: Any) -> ExecResult:
        if not isinstance(statement.selected_columns[0], sql_count):
            return await run_query(statement, *args, **kwargs)
        started.set()
        try:
            await asyncio.Event().wait()
            raise AssertionError("Count should be cancelled")
        finally:
            cancelled.set()

    app = make_app(connector)
    with patch.object(connector, "run_query_async", new=query):
        async with app.run_test() as pilot:
            screen = app.query_one(SchemaBrowserScreen)
            screen.query_one(Tree).select_node(table_node(screen))
            await browse_table(screen)
            await asyncio.wait_for(started.wait(), 5)
            preview = app.screen
            assert isinstance(preview, DataBrowserScreen)
            assert "Rows 1–50 · 1 column · counting…" in str(preview._status.render())
            await pilot.press("down")
            assert preview._table.cursor_coordinate.row == 1
            await pilot.press(key)
            await asyncio.wait_for(cancelled.wait(), 5)
            if key == "]":
                await app.workers.wait_for_complete()
                assert "Rows 51–75 · 1 column" in str(preview._status.render())
            assert not app.state.row_counts


async def test_count_supports_read_only_views_with_quoted_names(connector: SQLConnector) -> None:
    await connector.run_query_async('CREATE VIEW "items view" AS SELECT * FROM items')
    await connector.refresh_schema_async()
    connector.read_only = True
    app = make_app(connector)
    async with app.run_test() as pilot:
        screen = app.query_one(SchemaBrowserScreen)
        node = table_node(screen, "items view")
        screen.query_one(Tree).select_node(node)
        await browse_table(screen)
        await app.workers.wait_for_complete()
        preview = app.screen
        assert isinstance(preview, DataBrowserScreen)
        assert "Rows 1–50 of 75" in str(preview._status.render())
        assert "Order not guaranteed" in str(preview._status.render())
        assert isinstance(node.label, Text)
        assert node.label.plain == "items view  view  75 rows"
        await pilot.press("]")
        await app.workers.wait_for_complete()
        assert "Rows 51–75 of 75" in str(preview._status.render())
        assert "Order not guaranteed" in str(preview._status.render())


async def test_count_finishing_after_refresh_is_discarded(connector: SQLConnector) -> None:
    started = asyncio.Event()
    finish = asyncio.Event()

    run_query = connector.run_query_async

    async def query(statement: Any, *args: Any, **kwargs: Any) -> ExecResult:
        if not isinstance(statement.selected_columns[0], sql_count):
            return await run_query(statement, *args, **kwargs)
        started.set()
        await finish.wait()
        return ExecResult(df=pd.DataFrame({"count": [75]}))

    app = make_app(connector)
    with patch.object(connector, "run_query_async", new=query):
        async with app.run_test():
            screen = app.query_one(SchemaBrowserScreen)
            screen.query_one(Tree).select_node(table_node(screen))
            await browse_table(screen)
            await asyncio.wait_for(started.wait(), 5)
            await screen.action_refresh_schema()
            finish.set()
            await app.workers.wait_for_complete()
            assert table_node(screen).label.plain == "items"
            assert not app.state.row_counts


async def test_regular_result_browser_keeps_result_row_wording() -> None:
    screen = DataBrowserScreen(title="Result", df=pd.DataFrame({"value": [1]}))
    app: App[None] = App()
    async with app.run_test() as pilot:
        app.push_screen(screen)
        await pilot.pause()
        assert "1 row · 1 column" in str(screen._status.render())
        assert "Page" not in str(screen._status.render())
        assert "Prev page" not in str(screen._hint.render())
        assert "Next page" not in str(screen._hint.render())


async def test_regular_result_browser_paginates_materialized_rows() -> None:
    screen = DataBrowserScreen(title="Result", df=pd.DataFrame({"value": range(75)}))
    app: App[None] = App()
    async with app.run_test() as pilot:
        await app.push_screen(screen)
        assert "Rows 1–50 of 75" in str(screen._status.render())
        assert "Page 1/2" in str(screen._status.render())
        assert "[/] Prev/Next page" in str(screen._hint.render())
        await pilot.press("]")
        assert "Rows 51–75 of 75" in str(screen._status.render())
        assert "Page 2/2" in str(screen._status.render())


async def test_live_navigation_uses_current_page_for_inspection_and_browser(
    connector: SQLConnector, tmp_path: Path
) -> None:
    connector.schema.tables[0].num_rows = 50
    connector.config = connector.config.model_copy(update={"sql_query_cache_mode": "read_write", "cache_dir": tmp_path})
    app = make_app(connector)
    async with app.run_test() as pilot:
        explorer = app.query_one(SchemaBrowserScreen)
        explorer.query_one(Tree).select_node(table_node(explorer))
        await pilot.press("enter")
        await wait_for_table_open(explorer)
        screen = app.screen
        assert isinstance(screen, DataBrowserScreen)
        assert screen._df["value"].tolist() == list(range(50))
        assert "Rows 1–50 · 1 column" in str(screen._status.render())
        assert "Order not guaranteed" not in str(screen._status.render())
        first_hint = screen._hint.render()
        assert isinstance(first_hint, Content)
        prev_key = first_hint.plain.index("[/] Prev/Next page")
        next_key = prev_key + 2
        assert first_hint.get_style_at_offset(prev_key) == Style.parse(KEY_HINT_DIM)
        assert first_hint.get_style_at_offset(next_key) == Style.parse(KEY_HINT)
        await pilot.press("[")
        assert screen._df["value"].tolist() == list(range(50))
        await pilot.press("]")
        await app.workers.wait_for_complete()
        assert screen._df["value"].tolist() == list(range(50, 75))
        assert screen._table.row_count == 25
        last_hint = screen._hint.render()
        assert isinstance(last_hint, Content)
        assert last_hint.plain == first_hint.plain
        assert last_hint.get_style_at_offset(prev_key) == Style.parse(KEY_HINT)
        assert last_hint.get_style_at_offset(next_key) == Style.parse(KEY_HINT_DIM)
        await pilot.press("]")
        assert screen._df["value"].tolist() == list(range(50, 75))

        with patch.object(app, "show_table_in_browser_pane", create=True, return_value=True) as show:
            await pilot.press("b")
            assert show.call_args.args[0]["value"].tolist() == list(range(50, 75))
            assert show.call_args.kwargs["title"] == "data: main.items · Page 2"

        screen._table.move_cursor(row=0, column=1)
        await pilot.press("enter")
        cell = app.screen
        assert isinstance(cell, CellBrowserScreen)
        assert (cell._row_number, cell._display_text) == (51, "50")
        await pilot.press("escape", "[")
        await app.workers.wait_for_complete()
        assert screen._df["value"].tolist() == list(range(50))


async def test_sort_applies_to_whole_table_with_composite_key_tiebreaker(connector: SQLConnector) -> None:
    created = await connector.run_query_async(
        'CREATE TABLE keyed (a INTEGER, b INTEGER, "sort flag" INTEGER, PRIMARY KEY (a, b))'
    )
    inserted = await connector.run_query_async(
        "INSERT INTO keyed SELECT i % 3, i // 3, i % 2 FROM range(74, -1, -1) AS src(i)"
    )
    assert created.error is None and inserted.error is None
    await connector.refresh_schema_async()
    all_rows = sorted((i % 3, i // 3, i % 2) for i in range(75))
    app = make_app(connector)
    async with app.run_test() as pilot:
        schema = app.query_one(SchemaBrowserScreen)
        schema.query_one(Tree).select_node(table_node(schema, "keyed"))
        await browse_table(schema)
        await app.workers.wait_for_complete()
        screen = app.screen
        assert isinstance(screen, DataBrowserScreen)
        assert list(screen._df.itertuples(index=False, name=None)) == all_rows[:50]
        await pilot.press("]")
        await app.workers.wait_for_complete()
        assert list(screen._df.itertuples(index=False, name=None)) == all_rows[50:]

        screen._sort_by_column_index(3)
        await app.workers.wait_for_complete()
        sorted_rows = sorted(all_rows, key=lambda row: row[2])
        assert list(screen._df.itertuples(index=False, name=None)) == sorted_rows[:50]
        await pilot.press("]")
        await app.workers.wait_for_complete()
        assert list(screen._df.itertuples(index=False, name=None)) == sorted_rows[50:]

        screen._sort_by_column_index(3)
        await app.workers.wait_for_complete()
        assert list(screen._df.itertuples(index=False, name=None)) == sorted(all_rows, key=lambda row: -row[2])[:50]


async def test_sqlite_uses_unshadowed_rowid(connector: SQLConnector) -> None:
    sqlite = await SQLConnector.from_url_async("sqlite:///:memory:", read_only=False, config=connector.config)
    try:
        created = await sqlite.run_query_async("CREATE TABLE items (rowid INTEGER, value INTEGER)")
        inserted = await sqlite.run_query_async(
            "WITH RECURSIVE n(i) AS (SELECT 74 UNION ALL SELECT i-1 FROM n WHERE i>0) "
            "INSERT INTO items SELECT 0, i FROM n"
        )
        assert created.error is None and inserted.error is None
        await sqlite.refresh_schema_async()
        app = make_app(sqlite)
        with patch.object(sqlite, "run_query_async", wraps=sqlite.run_query_async) as query:
            async with app.run_test() as pilot:
                await browse_table(app.query_one(SchemaBrowserScreen), "items")
                await app.workers.wait_for_complete()
                screen = app.screen
                assert isinstance(screen, DataBrowserScreen)
                assert "ORDER BY _rowid_" in str(query.call_args_list[0].args[0])
                assert "Order not guaranteed" not in str(screen._status.render())
                assert screen._df["value"].tolist() == list(range(74, 24, -1))
                await pilot.press("]")
                await app.workers.wait_for_complete()
                assert screen._df["value"].tolist() == list(range(24, -1, -1))
    finally:
        await sqlite.close_async()


@pytest.mark.parametrize(
    ("backend", "ddl"),
    [
        ("duckdb", "CREATE TABLE items (id VARCHAR COLLATE NOCASE PRIMARY KEY)"),
        ("sqlite", "CREATE TABLE items (id TEXT COLLATE NOCASE, PRIMARY KEY (id COLLATE BINARY)) WITHOUT ROWID"),
    ],
)
async def test_collated_primary_key_has_stable_order_across_pages(backend: str, ddl: str) -> None:
    connector = await SQLConnector.from_url_async(f"{backend}:///:memory:", read_only=False)
    try:
        result = await connector.run_query_async(ddl)
        assert result.error is None
        keys = [f"x{i:02}" for i in range(49)]
        values = ", ".join(f"('{key}')" for key in [*keys, "y", "Y"])
        result = await connector.run_query_async(f"INSERT INTO items VALUES {values}")
        assert result.error is None
        await connector.refresh_schema_async()
        app = make_app(connector)
        async with app.run_test() as pilot:
            await browse_table(app.query_one(SchemaBrowserScreen), "items")
            screen = app.screen
            assert isinstance(screen, DataBrowserScreen)
            assert screen._df["id"].tolist() == [*keys, "Y"]
            await pilot.press("]")
            await app.workers.wait_for_complete()
            assert screen._df["id"].tolist() == ["y"]
    finally:
        await connector.close_async()


@pytest.mark.parametrize("backend", ["bigquery", "snowflake", "redshift", "databricks"])
def test_advisory_primary_key_is_not_used_for_default_order(backend: str) -> None:
    table = SQLTableSchema(
        name="items",
        is_view=False,
        columns=[SQLColumnSchema(name="id", dtype="BIGINT", nullable=False, examples=[])],
        primary_key=["id"],
        foreign_keys=[],
    )
    assert _browse_key(table, backend) == ()


@pytest.mark.parametrize("limit", [1, 50])
async def test_page_lookahead_respects_connector_row_limit(connector: SQLConnector, limit: int) -> None:
    connector.config = connector.config.model_copy(update={"max_result_rows": limit})
    first_page_size = max(1, limit - 1)
    app = make_app(connector)
    async with app.run_test() as pilot:
        await browse_table(app.query_one(SchemaBrowserScreen), "items")
        screen = app.screen
        assert isinstance(screen, DataBrowserScreen)
        assert screen._df["value"].tolist() == list(range(first_page_size))
        await pilot.press("]")
        await app.workers.wait_for_complete()
        assert screen._df["value"].tolist() == list(range(first_page_size, min(2 * first_page_size, 75)))


@pytest.mark.parametrize("close", [False, True])
async def test_slow_page_can_be_retried_on_error_or_cancelled_on_close(connector: SQLConnector, close: bool) -> None:
    connector.schema.tables[0].num_rows = 75
    started = asyncio.Event()
    fail = asyncio.Event()
    stopped = asyncio.Event()
    run_query = connector.run_query_async
    next_requests = 0

    async def query(statement: Any, parameters: Any, **kwargs: Any) -> ExecResult:
        nonlocal next_requests
        if parameters["page_offset"] == 50:
            next_requests += 1
            if next_requests == 1:
                started.set()
                try:
                    await fail.wait()
                finally:
                    stopped.set()
                return ExecResult(error=ErrorInfo(exc_type="TimeoutError", message="Timed out"))
        return await run_query(statement, parameters, **kwargs)

    app = make_app(connector)
    with patch.object(connector, "run_query_async", new=query):
        async with app.run_test() as pilot:
            explorer_screen = app.screen
            await browse_table(app.query_one(SchemaBrowserScreen), "items")
            await pilot.press("]")
            await asyncio.wait_for(started.wait(), 5)
            screen = app.screen
            assert isinstance(screen, DataBrowserScreen)
            assert "Loading page…" in str(screen._status.render())
            await pilot.press("]")
            assert next_requests == 1
            if close:
                await pilot.press("escape")
                await asyncio.wait_for(stopped.wait(), 5)
                assert app.screen is explorer_screen
                return
            fail.set()
            await app.workers.wait_for_complete()
            assert "Could not load page: Timed out" in str(screen._status.render())
            assert screen._df["value"].tolist() == list(range(50))
            await pilot.press("]")
            await app.workers.wait_for_complete()
            assert screen._df["value"].tolist() == list(range(50, 75))
            assert "Could not load page" not in str(screen._status.render())
