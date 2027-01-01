"""Tests for RunSubagentForEachRowTool — key validation and write-back error surfacing.

The per-row subagent LLM is stubbed with a ``FunctionModel`` that calls the
``submit_answer`` structured-output tool with a fixed value for every output column,
so the tests assert on validation and write-back behavior rather than any model
behavior.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from collections.abc import Callable
from typing import Any, AsyncGenerator

import pytest
from pydantic import BaseModel
from PIL import Image
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

import tabulaflow.agents.enrichment as enrichment_module
import pandas as pd
from tabulaflow.agents.chat.session import ChatSession
from tabulaflow.agents.enrichment import DataFrameEnricher
from tabulaflow.agents.message_store import MessageStore
from tabulaflow.agents.tools.browser.tool import BROWSER_TOOL_NAMES, WebBrowserTool
from tabulaflow.agents.tools.protocols import ToolProgressUpdate
from tabulaflow.agents.trace import Trajectory
from tabulaflow.data.config import SQLConnectorConfig
from tabulaflow.data.registry import DataConnectorRegistry
from tabulaflow.data.sql import SQLConnector
from tabulaflow.agents.tools.run_subagent_for_each_row import RunSubagentForEachRowTool
from tabulaflow.agents.tools.shell.tool import ExecuteBashTool


def _emit_const(value: object) -> Callable[[list[ModelMessage], AgentInfo], ModelResponse]:
    """Stub subagent: call ``submit_answer`` with every output field set to ``value``."""

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        emit = next(t for t in info.output_tools if t.name == "submit_answer")
        fields = list((emit.parameters_json_schema.get("properties") or {}).keys())
        return ModelResponse(parts=[ToolCallPart(tool_name="submit_answer", args={f: value for f in fields})])

    return fn


def _ctx() -> Any:
    return SimpleNamespace(tool_call_id="test-call")


def _png() -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (1, 1), "red").save(output, format="PNG")
    return output.getvalue()


class _AnthropicFunctionModel(FunctionModel):
    """Function model that exercises the Anthropic output-selection path."""

    @property
    def system(self) -> str:
        return "anthropic"


def _emit_native(kind: str, data: dict[str, object]) -> Callable[[list[ModelMessage], AgentInfo], ModelResponse]:
    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert info.output_tools == []
        assert info.model_request_parameters.output_mode == "native"
        payload = {"result": {"kind": kind, "data": data}}
        return ModelResponse(parts=[TextPart(content=json.dumps(payload))])

    return fn


async def _rows(conn: SQLConnector, query: str) -> list[dict[str, Any]]:
    res = await conn.run_query_async(query)
    assert res.error is None and res.df is not None, res.error
    return list(res.df.to_dict(orient="records"))


@pytest.fixture
async def conn(tmp_path: Path) -> AsyncGenerator[SQLConnector, None]:
    db_path = tmp_path / "workspace.duckdb"
    connector = await SQLConnector.from_url_async(
        global_id="test-workspace",
        url=f"duckdb:///{db_path}",
        display_name="workspace",
        read_only=False,
        config=SQLConnectorConfig(schema_cache_mode="off", sql_query_cache_mode="off"),
    )
    try:
        yield connector
    finally:
        await connector.close_async()


def _tool(conn: SQLConnector, value: object = "OUT", *, store_metadata: bool = False) -> RunSubagentForEachRowTool:
    return RunSubagentForEachRowTool(
        conn, subagent_llm=FunctionModel(_emit_const(value)), store_metadata=store_metadata
    )


class TestHappyPath:
    async def test_writes_each_row(self, conn: SQLConnector) -> None:
        await conn.run_query_async("CREATE TABLE t(id INTEGER, label VARCHAR)")
        await conn.run_query_async("INSERT INTO t VALUES (1,NULL),(2,NULL),(3,NULL)")

        summary = await _tool(conn, "DONE").__call__(
            _ctx(),
            None,
            "t",
            task_query="SELECT * FROM t",
            task_instruction="x",
            key_columns=["id"],
            output_columns=["label"],
        )
        assert "succeeded for 3 rows, failed for 0 rows" in summary
        assert [r["label"] for r in await _rows(conn, "SELECT label FROM t")] == ["DONE", "DONE", "DONE"]

    async def test_writes_multiple_typed_columns_across_types(self, conn: SQLConnector) -> None:
        # Cover the full scalar type matrix in one multi-column UPDATE: text, the three
        # integer widths (SMALLINT/INTEGER/BIGINT — note BIGINT/SMALLINT introspect to
        # the canonical BIG_INTEGER/SMALL_INTEGER tokens), float/double/decimal, bool,
        # date, timestamp, and an omitted column landing as NULL.
        await conn.run_query_async(
            "CREATE TABLE t(id INTEGER, s VARCHAR, sm SMALLINT, big BIGINT, d DOUBLE, "
            "dec DECIMAL(10,2), b BOOLEAN, dt DATE, ts TIMESTAMP, nul VARCHAR)"
        )
        await conn.run_query_async("INSERT INTO t(id) VALUES (1),(2)")
        # Refresh so output-column types resolve and submit_answer is typed accordingly.
        await conn.refresh_schema_async()

        emit = {
            "s": "hi", "sm": 7, "big": 9_999_999_999, "d": 3.5, "dec": 12.34,
            "b": True, "dt": "2024-03-15", "ts": "2024-03-15T10:30:00", "nul": None,
        }  # fmt: skip

        def stub(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return ModelResponse(parts=[ToolCallPart(tool_name="submit_answer", args=emit)])

        tool = RunSubagentForEachRowTool(conn, subagent_llm=FunctionModel(stub))
        summary = await tool.execute(
            None,
            "t",
            task_query="SELECT * FROM t",
            task_instruction="x",
            key_columns=["id"],
            output_columns=["s", "sm", "big", "d", "dec", "b", "dt", "ts", "nul"],
        )
        assert "succeeded for 2 rows, failed for 0 rows" in summary

        import datetime
        from decimal import Decimal

        row = (await _rows(conn, "SELECT * FROM t ORDER BY id"))[0]
        assert row["s"] == "hi"
        assert row["sm"] == 7 and row["big"] == 9_999_999_999
        assert row["d"] == 3.5 and row["dec"] == Decimal("12.34")
        assert row["b"] is True
        assert row["dt"] == datetime.date(2024, 3, 15)
        assert row["ts"] == datetime.datetime(2024, 3, 15, 10, 30, 0)
        assert row["nul"] is None

    async def test_anthropic_uses_native_output_with_thinking(self, conn: SQLConnector) -> None:
        await conn.run_query_async("CREATE TABLE t(id INTEGER, label VARCHAR)")
        await conn.run_query_async("INSERT INTO t VALUES (1,NULL)")
        model = _AnthropicFunctionModel(_emit_native("Answer", {"label": "DONE"}))
        tool = RunSubagentForEachRowTool(conn, subagent_llm=model, model_settings={"thinking": "high"})

        summary = await tool.__call__(
            _ctx(),
            None,
            "t",
            task_query="SELECT * FROM t",
            task_instruction="x",
            key_columns=["id"],
            output_columns=["label"],
        )

        assert "succeeded for 1 rows, failed for 0 rows" in summary
        assert await _rows(conn, "SELECT label FROM t") == [{"label": "DONE"}]

    async def test_anthropic_native_abort_is_recorded(self, conn: SQLConnector) -> None:
        await conn.run_query_async("CREATE TABLE t(id INTEGER, label VARCHAR)")
        await conn.run_query_async("INSERT INTO t VALUES (1,NULL)")
        model = _AnthropicFunctionModel(_emit_native("AbortTask", {"message": "missing source"}))
        tool = RunSubagentForEachRowTool(
            conn,
            subagent_llm=model,
            model_settings={"thinking": "high"},
            store_metadata=True,
        )

        summary = await tool.__call__(
            _ctx(),
            None,
            "t",
            task_query="SELECT * FROM t",
            task_instruction="x",
            key_columns=["id"],
            output_columns=["label"],
        )

        assert "succeeded for 0 rows, failed for 1 rows" in summary
        rows = await _rows(conn, "SELECT label, _subagent_exception FROM t")
        assert rows == [{"label": None, "_subagent_exception": "AbortTask: missing source"}]


class TestMediaInput:
    async def test_attaches_detected_media_and_renders_a_descriptor(self, conn: SQLConnector) -> None:
        image = _png()
        await conn.run_query_async("CREATE TABLE t(id INTEGER, image BLOB, label VARCHAR)")
        await conn.run_query_async("INSERT INTO t VALUES (1, ?, NULL)", (image,))

        def stub(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            request = next(message for message in reversed(messages) if isinstance(message, ModelRequest))
            prompt = next(part for part in request.parts if isinstance(part, UserPromptPart))
            assert isinstance(prompt.content, list)
            assert isinstance(prompt.content[0], str)
            assert "classify [Media #1: image/png" in prompt.content[0]
            assert prompt.content[1] == "Media #1 from column image:"
            assert isinstance(prompt.content[2], BinaryContent)
            assert prompt.content[2].data == image
            emit = next(tool for tool in info.output_tools if tool.name == "submit_answer")
            return ModelResponse(parts=[ToolCallPart(tool_name=emit.name, args={"label": "image"})])

        summary = await RunSubagentForEachRowTool(conn, subagent_llm=FunctionModel(stub)).execute(
            None,
            "t",
            task_query="SELECT id, image FROM t",
            task_instruction="classify {{ image }}",
            key_columns=["id"],
            output_columns=["label"],
        )

        assert "succeeded for 1 rows" in summary
        assert await _rows(conn, "SELECT label FROM t") == [{"label": "image"}]

    async def test_accepts_data_uri_media(self, conn: SQLConnector) -> None:
        image = _png()
        uri = f"data:image/png;base64,{base64.b64encode(image).decode()}"
        await conn.run_query_async("CREATE TABLE t(id INTEGER, image VARCHAR, label VARCHAR)")
        await conn.run_query_async("INSERT INTO t VALUES (1, ?, NULL)", (uri,))
        seen_media = False

        def stub(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            nonlocal seen_media
            seen_media = any(
                isinstance(item, BinaryContent)
                for message in messages
                if isinstance(message, ModelRequest)
                for part in message.parts
                if isinstance(part, UserPromptPart) and isinstance(part.content, list)
                for item in part.content
            )
            return ModelResponse(parts=[ToolCallPart(tool_name="submit_answer", args={"label": "image"})])

        summary = await RunSubagentForEachRowTool(conn, subagent_llm=FunctionModel(stub)).execute(
            None,
            "t",
            task_query="SELECT id, image FROM t",
            task_instruction="classify the image",
            key_columns=["id"],
            output_columns=["label"],
        )

        assert "succeeded for 1 rows" in summary
        assert seen_media

    async def test_attaches_multiple_media_from_one_collection_cell(self, conn: SQLConnector) -> None:
        images = [_png(), _png()]
        await conn.run_query_async("CREATE TABLE t(id INTEGER, images BLOB[], label VARCHAR)")
        await conn.run_query_async("INSERT INTO t VALUES (1, ?, NULL)", (images,))

        def stub(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            request = next(message for message in reversed(messages) if isinstance(message, ModelRequest))
            prompt = next(part for part in request.parts if isinstance(part, UserPromptPart))
            assert isinstance(prompt.content, list)
            assert isinstance(prompt.content[0], str)
            assert "[Media #1: image/png" in prompt.content[0]
            assert "[Media #2: image/png" in prompt.content[0]
            assert prompt.content[1] == "Media #1 from column images[0]:"
            assert isinstance(prompt.content[2], BinaryContent)
            assert prompt.content[3] == "Media #2 from column images[1]:"
            assert isinstance(prompt.content[4], BinaryContent)
            return ModelResponse(parts=[ToolCallPart(tool_name="submit_answer", args={"label": "two images"})])

        summary = await RunSubagentForEachRowTool(conn, subagent_llm=FunctionModel(stub)).execute(
            None,
            "t",
            task_query="SELECT id, images FROM t",
            task_instruction="classify {{ images }}",
            key_columns=["id"],
            output_columns=["label"],
        )

        assert "succeeded for 1 rows" in summary
        assert await _rows(conn, "SELECT label FROM t") == [{"label": "two images"}]

    async def test_unknown_binary_fails_before_fanout(self, conn: SQLConnector) -> None:
        await conn.run_query_async("CREATE TABLE t(id INTEGER, payload BLOB, label VARCHAR)")
        await conn.run_query_async("INSERT INTO t VALUES (1, 'not media'::BLOB, NULL)")
        calls = 0

        def stub(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            nonlocal calls
            calls += 1
            raise AssertionError("subagent should not run")

        summary = await RunSubagentForEachRowTool(conn, subagent_llm=FunctionModel(stub)).__call__(
            _ctx(),
            None,
            "t",
            task_query="SELECT id, payload FROM t",
            task_instruction="inspect the payload",
            key_columns=["id"],
            output_columns=["label"],
        )

        assert summary.startswith("(error:")
        assert "row 1, column 'payload'" in summary
        assert "provide valid inline image/PDF bytes or omit the column" in summary
        assert calls == 0
        assert await _rows(conn, "SELECT label FROM t") == [{"label": None}]

    @pytest.mark.parametrize(
        "value, source",
        [
            ({"bytes": None, "path": "one.jpg"}, "images"),
            ([{"bytes": None, "path": "one.jpg"}, {"bytes": None, "path": "two.jpg"}], "images[0]"),
        ],
    )
    def test_path_backed_media_fails_with_actionable_guidance(self, value: object, source: str) -> None:
        with pytest.raises(ValueError) as exc_info:
            enrichment_module.prepare_rows(pd.DataFrame({"images": [value]}), "inspect")

        message = str(exc_info.value)
        assert f"column '{source}'" in message
        assert "path-backed media 'one.jpg' has no inline bytes" in message
        assert "download the referenced file and import its bytes" in message
        assert "or omit the column" in message

    async def test_oversized_data_uri_is_rejected_without_decoding(
        self, conn: SQLConnector, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await conn.run_query_async("CREATE TABLE t(id INTEGER, image VARCHAR, label VARCHAR)")
        await conn.run_query_async("INSERT INTO t VALUES (1, 'data:image/png;base64,MTIzNDU=', NULL)")
        monkeypatch.setattr(enrichment_module, "_MAX_MEDIA_BYTES_PER_ROW", 4)

        def fail_decode(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("oversized Data URI was decoded")

        monkeypatch.setattr("tabulaflow.agents.media.to_binary_content", fail_decode)
        summary = await _tool(conn).__call__(
            _ctx(),
            None,
            "t",
            task_query="SELECT id, image FROM t",
            task_instruction="inspect the image",
            key_columns=["id"],
            output_columns=["label"],
        )

        assert summary.startswith("(error:")
        assert "5 bytes exceeds 4-byte limit" in summary


class TestWriteBackErrorSurfaced:
    async def test_integer_output_column_rejects_text_and_is_reported(self, conn: SQLConnector) -> None:
        # Real-world failure: an all-NULL untyped column from VALUES is inferred
        # INTEGER, so writing the subagent's text output fails. The error must be
        # surfaced (row counted as failed), not silently swallowed as success.
        await conn.run_query_async(
            "CREATE TABLE t AS SELECT * FROM (VALUES (1, NULL), (2, NULL)) AS v(id, page_message_id)"
        )
        assert "INTEGER" in str(await conn.run_query_async("DESCRIBE t"))

        summary = await _tool(conn, "M123", store_metadata=True).__call__(
            _ctx(),
            None,
            "t",
            task_query="SELECT id FROM t",
            task_instruction="x",
            key_columns=["id"],
            output_columns=["page_message_id"],
        )
        assert "succeeded for 0 rows, failed for 2 rows" in summary
        assert "write-back failed" in summary
        # The failure is recorded per-row, and the value stays unwritten (NULL).
        rows = await _rows(conn, "SELECT page_message_id, _subagent_exception FROM t")
        assert all(r["page_message_id"] is None for r in rows)
        assert all(r["_subagent_exception"] and "write-back failed" in r["_subagent_exception"] for r in rows)


class TestKeyValidation:
    async def test_empty_key_rejected(self, conn: SQLConnector) -> None:
        await conn.run_query_async("CREATE TABLE t(id INTEGER, label VARCHAR)")
        await conn.run_query_async("INSERT INTO t VALUES (1,NULL)")
        summary = await _tool(conn).__call__(
            _ctx(),
            None,
            "t",
            task_query="SELECT * FROM t",
            task_instruction="x",
            key_columns=[],
            output_columns=["label"],
        )
        assert summary.startswith("(error:") and "non-empty" in summary

    async def test_non_unique_key_rejected(self, conn: SQLConnector) -> None:
        await conn.run_query_async("CREATE TABLE t(grp VARCHAR, label VARCHAR)")
        await conn.run_query_async("INSERT INTO t VALUES ('a',NULL),('a',NULL),('b',NULL)")
        summary = await _tool(conn).__call__(
            _ctx(),
            None,
            "t",
            task_query="SELECT * FROM t",
            task_instruction="x",
            key_columns=["grp"],
            output_columns=["label"],
        )
        assert summary.startswith("(error:") and "not unique" in summary
        # Nothing written — rejected before fan-out.
        assert all(r["label"] is None for r in await _rows(conn, "SELECT label FROM t"))

    async def test_null_key_rejected(self, conn: SQLConnector) -> None:
        await conn.run_query_async("CREATE TABLE t(id INTEGER, label VARCHAR)")
        await conn.run_query_async("INSERT INTO t VALUES (1,NULL),(NULL,NULL)")
        summary = await _tool(conn).__call__(
            _ctx(),
            None,
            "t",
            task_query="SELECT * FROM t",
            task_instruction="x",
            key_columns=["id"],
            output_columns=["label"],
        )
        assert summary.startswith("(error:") and "NULL" in summary

    async def test_key_not_a_table_column_rejected(self, conn: SQLConnector) -> None:
        # A key projected from a joined table (not a column of the target) can't
        # address target rows on write-back.
        await conn.run_query_async("CREATE TABLE t(id INTEGER, label VARCHAR)")
        await conn.run_query_async("CREATE TABLE meta(id INTEGER, tag VARCHAR)")
        await conn.run_query_async("INSERT INTO t VALUES (1,NULL),(2,NULL)")
        await conn.run_query_async("INSERT INTO meta VALUES (1,'x'),(2,'y')")
        summary = await _tool(conn).__call__(
            _ctx(),
            None,
            "t",
            task_query="SELECT t.id, m.tag FROM t JOIN meta m ON t.id = m.id",
            task_instruction="x",
            key_columns=["tag"],
            output_columns=["label"],
        )
        assert summary.startswith("(error:") and "tag" in summary


class TestTemplateValidation:
    async def test_unknown_placeholder_rejected_up_front(self, conn: SQLConnector) -> None:
        await conn.run_query_async("CREATE TABLE t(id INTEGER, txt VARCHAR, label VARCHAR)")
        await conn.run_query_async("INSERT INTO t VALUES (1,'a',NULL)")
        # A direct typo and the otherwise-silent ``default(...)`` form are both caught
        # before any fan-out; nothing is written.
        for instr in ("do {{ txtt }}", "do {{ foo | default('') }}"):
            summary = await _tool(conn).__call__(
                _ctx(),
                None,
                "t",
                task_query="SELECT id, txt FROM t",
                task_instruction=instr,
                key_columns=["id"],
                output_columns=["label"],
            )
            assert summary.startswith("(error:") and "not in the input columns" in summary
        assert all(r["label"] is None for r in await _rows(conn, "SELECT label FROM t"))

    async def test_valid_placeholder_accepted(self, conn: SQLConnector) -> None:
        await conn.run_query_async("CREATE TABLE t(id INTEGER, txt VARCHAR, label VARCHAR)")
        await conn.run_query_async("INSERT INTO t VALUES (1,'a',NULL)")
        summary = await _tool(conn, "DONE").__call__(
            _ctx(),
            None,
            "t",
            task_query="SELECT id, txt FROM t",
            task_instruction="classify {{ txt }}",
            key_columns=["id"],
            output_columns=["label"],
        )
        assert "succeeded for 1 rows" in summary


async def test_writes_completed_rows_before_batch_finishes_and_keeps_partial_success(
    conn: SQLConnector, tmp_path: Path
) -> None:
    await conn.run_query_async("CREATE TABLE t(id INTEGER PRIMARY KEY, label VARCHAR)")
    await conn.run_query_async("INSERT INTO t VALUES (1,NULL),(2,NULL)")
    first_saved = asyncio.Event()
    release_second = asyncio.Event()
    progress: list[tuple[int, int | None]] = []

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompt = next(
            part.content for message in messages for part in message.parts if isinstance(part, UserPromptPart)
        )
        if prompt == "2":
            await release_second.wait()
            raise RuntimeError("source unavailable")
        return ModelResponse(parts=[ToolCallPart("submit_answer", {"label": "DONE"})])

    def on_progress(update: ToolProgressUpdate) -> None:
        progress.append((update.completed, update.total))
        if update.completed == 1:
            first_saved.set()

    tool = RunSubagentForEachRowTool(
        conn, subagent_llm=FunctionModel(respond), store_metadata=True, trajectory_log_dir=tmp_path / "traces"
    )
    tool.on_progress = on_progress
    async with asyncio.timeout(5):
        task = asyncio.create_task(
            tool.execute(
                None,
                "t",
                task_query="SELECT id FROM t ORDER BY id",
                task_instruction="{{ id }}",
                key_columns=["id"],
                output_columns=["label"],
            )
        )
        try:
            await first_saved.wait()
            assert not task.done()
            rows = await _rows(conn, "SELECT label, _subagent_trajectory FROM t ORDER BY id")
            assert rows[0]["label"] == "DONE" and rows[0]["_subagent_trajectory"] is not None
            assert rows[1]["label"] is None
        finally:
            release_second.set()
        summary = await task
    assert "succeeded for 1 rows, failed for 1 rows" in summary
    rows = await _rows(conn, "SELECT label, _subagent_exception FROM t ORDER BY id")
    assert rows == [
        {"label": "DONE", "_subagent_exception": None},
        {"label": None, "_subagent_exception": "RuntimeError: source unavailable"},
    ]
    assert progress == [(0, 2), (1, 2), (2, 2)]
    assert len(list((tmp_path / "traces").glob("*/row-1.md"))) == 1


async def test_unrecorded_enrichment_does_not_depend_on_trajectory_conversion(
    conn: SQLConnector, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_conversion(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Unrecorded enrichment should not convert trajectories")

    monkeypatch.setattr(Trajectory, "from_pydantic_ai_messages", fail_conversion)

    class Label(BaseModel):
        label: str

    enricher = DataFrameEnricher(llm=FunctionModel(_emit_const("DONE")))
    result = await enricher.enrich(pd.DataFrame({"id": [1]}), record_type=Label, instruction="classify {{ id }}")
    assert result["label"].tolist() == ["DONE"]

    await conn.run_query_async("CREATE TABLE t(id INTEGER PRIMARY KEY, label VARCHAR)")
    await conn.run_query_async("INSERT INTO t VALUES (1,NULL)")
    summary = await _tool(conn, "DONE").execute(
        None,
        "t",
        task_query="SELECT id FROM t",
        task_instruction="classify {{ id }}",
        key_columns=["id"],
        output_columns=["label"],
    )
    assert "succeeded for 1 rows, failed for 0 rows" in summary
    assert await _rows(conn, "SELECT label FROM t") == [{"label": "DONE"}]


async def test_optional_tools_and_browser_cleanup_on_cancellation(
    conn: SQLConnector, monkeypatch: pytest.MonkeyPatch
) -> None:
    await conn.run_query_async("CREATE TABLE t(id INTEGER PRIMARY KEY, label VARCHAR)")
    await conn.run_query_async("INSERT INTO t VALUES (1,NULL),(2,NULL),(3,NULL)")
    browsers: list[WebBrowserTool] = []
    closed: list[WebBrowserTool] = []
    ready = asyncio.Event()
    never = asyncio.Event()
    calls = 0

    class TrackingBrowser(WebBrowserTool):
        def __init__(self) -> None:
            super().__init__()
            browsers.append(self)

        async def close(self) -> None:
            await super().close()
            closed.append(self)

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        names = {tool.name for tool in info.function_tools}
        assert {
            "browser_navigate",
            "run_query",
            "run_subagent_for_each_row",
            "extract_rows_from_documents",
            "add_canonical_name",
        } <= names
        calls += 1
        if calls == 2:
            ready.set()
        await never.wait()
        raise AssertionError("cancelled model resumed")

    monkeypatch.setattr(enrichment_module, "WebBrowserTool", TrackingBrowser)
    registry = DataConnectorRegistry()
    registry.register(conn, alias="workspace")
    tool = RunSubagentForEachRowTool(conn, subagent_llm=FunctionModel(respond), registry=registry, max_concurrency=2)
    async with asyncio.timeout(5):
        task = asyncio.create_task(
            tool.execute(
                None,
                "t",
                task_query="SELECT id FROM t ORDER BY id",
                task_instruction="{{ id }}",
                key_columns=["id"],
                output_columns=["label"],
                enable_browser_tools=True,
                enable_nested_subagents=True,
                enable_run_query_tool=True,
            )
        )
        await ready.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(browsers) == 2 and set(closed) == set(browsers)
    assert await _rows(conn, "SELECT label FROM t") == [{"label": None}] * 3


async def test_nested_agent_truncation_keeps_inline_media(conn: SQLConnector, monkeypatch: pytest.MonkeyPatch) -> None:
    image = _png()
    await conn.run_query_async("CREATE TABLE t(id INTEGER PRIMARY KEY, image BLOB, label VARCHAR)")
    await conn.run_query_async("INSERT INTO t VALUES (1, ?, NULL)", (image,))
    monkeypatch.setattr(enrichment_module, "MESSAGE_THRESHOLD_CHARS", 10)
    registry = DataConnectorRegistry()
    registry.register(conn, alias="workspace")

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompt = next(
            part.content for message in messages for part in message.parts if isinstance(part, UserPromptPart)
        )
        assert isinstance(prompt, list) and isinstance(prompt[0], str)
        assert "M1" in prompt[0]
        assert any(isinstance(item, BinaryContent) and item.data == image for item in prompt)
        assert "run_query" in {tool.name for tool in info.function_tools}
        return ModelResponse(parts=[ToolCallPart("submit_answer", {"label": "image"})])

    tool = RunSubagentForEachRowTool(
        conn, subagent_llm=FunctionModel(respond), registry=registry, message_store=MessageStore(conn)
    )
    summary = await tool.execute(
        None,
        "t",
        task_query="SELECT id, image FROM t",
        task_instruction="Describe this attached image: {{ image }}",
        key_columns=["id"],
        output_columns=["label"],
        enable_nested_subagents=True,
    )
    assert "succeeded for 1 rows, failed for 0 rows" in summary
    assert await _rows(conn, "SELECT label FROM t") == [{"label": "image"}]


@pytest.mark.skipif(os.name != "posix", reason="Shell jobs require POSIX")
async def test_chat_row_shells_use_mktemp_in_shared_scratch(
    conn: SQLConnector, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    await conn.run_query_async("CREATE TABLE t(id INTEGER PRIMARY KEY, label VARCHAR)")
    await conn.run_query_async("INSERT INTO t VALUES (1,NULL),(2,NULL)")

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        returns = [part.content for message in messages for part in message.parts if isinstance(part, ToolReturnPart)]
        if returns:
            return _emit_const(str(returns[-1]).splitlines()[0])(messages, info)
        shell = next(tool for tool in info.function_tools if tool.name == "execute_bash")
        assert "mode" not in shell.parameters_json_schema["properties"]
        command = 'mktemp -d "$SCRATCH/task.XXXXXXXX"'
        return ModelResponse(parts=[ToolCallPart("execute_bash", {"command": command})])

    async with ChatSession(
        registry=DataConnectorRegistry(),
        workspace=conn,
        model="test",
        reasoning="medium",
        working_dir=tmp_path,
        session_dir=tmp_path / "session",
    ) as chat:
        tool = chat._tools.run_subagent_for_each_row
        assert tool is not None
        tool.subagent_llm = FunctionModel(respond)
        summary = await tool(
            _ctx(),
            None,
            "t",
            task_query="SELECT id FROM t",
            task_instruction="{{ id }}",
            key_columns=["id"],
            output_columns=["label"],
            enable_bash_tool=True,
        )
        assert "succeeded for 2 rows" in summary, summary
        paths = {Path(row["label"]) for row in await _rows(conn, "SELECT label FROM t")}
        root = tmp_path / "session" / "scratch"
        assert len(paths) == 2 and all(path.parent == root for path in paths)
        assert paths == set(root.iterdir())
        bash = chat._tools.bash
        assert bash is not None and bash.metrics().num_calls == 2
        assert (await bash('echo "$SCRATCH"')).splitlines()[0] == str(root)


@pytest.mark.skipif(os.name != "posix", reason="Shell jobs require POSIX")
@pytest.mark.parametrize("parent,child", [(False, True), (True, False), (True, True)])
async def test_nested_bash_requires_opt_in_at_each_level(
    conn: SQLConnector, tmp_path: Path, parent: bool, child: bool
) -> None:
    await conn.run_query_async("CREATE TABLE t(id INTEGER PRIMARY KEY, label VARCHAR)")
    await conn.run_query_async("INSERT INTO t VALUES (1,NULL),(2,NULL)")

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        tools = {tool.name: tool for tool in info.function_tools}
        nested = tools.get("run_subagent_for_each_row")
        if nested is None:
            return _emit_const("bash" if "execute_bash" in tools else "none")(messages, info)
        assert ("execute_bash" in tools) == parent
        assert "enable_bash_tool" in nested.parameters_json_schema["properties"]
        returns = [part.content for message in messages for part in message.parts if isinstance(part, ToolReturnPart)]
        if returns:
            return _emit_const(str(returns[-1]))(messages, info)
        args: dict[str, object] = {
            "schema_name": None,
            "table_name": "t",
            "task_query": "SELECT id FROM t WHERE id=2",
            "task_instruction": "child",
            "key_columns": ["id"],
            "output_columns": ["label"],
        }
        if child:
            args["enable_bash_tool"] = True
        return ModelResponse(parts=[ToolCallPart(nested.name, args)])

    bash = ExecuteBashTool(tmp_path)
    try:
        tool = RunSubagentForEachRowTool(conn, subagent_llm=FunctionModel(respond), bash_tool=bash)
        summary = await tool.execute(
            None,
            "t",
            task_query="SELECT id FROM t WHERE id=1",
            task_instruction="parent",
            key_columns=["id"],
            output_columns=["label"],
            enable_nested_subagents=True,
            enable_bash_tool=parent,
        )
    finally:
        await bash.close()
    assert "succeeded for 1 rows" in summary, summary
    first, second = await _rows(conn, "SELECT label FROM t ORDER BY id")
    if parent:
        assert second["label"] == ("bash" if child else "none")
    else:
        assert first["label"] == "(error: Bash is unavailable to this agent and cannot be delegated to subagents.)"
        assert second["label"] is None


async def test_query_configuration_fails_before_metadata_mutations(conn: SQLConnector) -> None:
    await conn.run_query_async("CREATE TABLE t(id INTEGER PRIMARY KEY, label VARCHAR)")
    await conn.run_query_async("INSERT INTO t VALUES (1,NULL)")
    with pytest.raises(ValueError, match="requires a registry"):
        await _tool(conn, store_metadata=True).execute(
            None,
            "t",
            task_query="SELECT id FROM t",
            task_instruction="classify {{ id }}",
            key_columns=["id"],
            output_columns=["label"],
            enable_run_query_tool=True,
        )
    assert await _rows(conn, "SELECT * FROM t") == [{"id": 1, "label": None}]


async def test_nested_browser_agents_release_shared_capacity_and_keep_progress_separate(
    conn: SQLConnector, monkeypatch: pytest.MonkeyPatch
) -> None:
    await conn.run_query_async("CREATE TABLE t(id INTEGER PRIMARY KEY, label VARCHAR)")
    await conn.run_query_async("INSERT INTO t VALUES (1,NULL),(2,NULL)")
    page_budget = asyncio.Semaphore(1)
    browsers: list[LimitedBrowser] = []
    visits: list[str] = []
    progress: list[tuple[int, int | None]] = []

    class LimitedBrowser(WebBrowserTool):
        def __init__(self) -> None:
            super().__init__()
            self.holds_page = False
            self.closed = False
            browsers.append(self)

        async def browser_navigate(self, url: str, tab: str | None = None) -> str:
            assert self._suspend_depth == 0
            if not self.holds_page:
                await page_budget.acquire()
                self.holds_page = True
            visits.append(url)
            return url

        async def _drop_tabs(self) -> None:
            if self.holds_page:
                self.holds_page = False
                page_budget.release()
            await super()._drop_tabs()

        async def close(self) -> None:
            await super().close()
            self.closed = True

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompt = next(
            part.content for message in messages for part in message.parts if isinstance(part, UserPromptPart)
        )
        returns = [part for message in messages for part in message.parts if isinstance(part, ToolReturnPart)]
        if not returns:
            return ModelResponse(parts=[ToolCallPart("browser_navigate", {"url": f"https://example.com/{prompt}"})])
        if prompt == "parent" and len(returns) == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "run_subagent_for_each_row",
                        {
                            "schema_name": None,
                            "table_name": "t",
                            "task_query": "SELECT id FROM t WHERE id = 2",
                            "task_instruction": "child",
                            "key_columns": ["id"],
                            "output_columns": ["label"],
                            "enable_browser_tools": True,
                        },
                    )
                ]
            )
        if prompt == "parent":
            assert isinstance(returns[-1].content, str)
            assert "succeeded for 1 rows, failed for 0 rows" in returns[-1].content
        return ModelResponse(parts=[ToolCallPart("submit_answer", {"label": prompt})])

    monkeypatch.setattr(enrichment_module, "WebBrowserTool", LimitedBrowser)
    tool = RunSubagentForEachRowTool(conn, subagent_llm=FunctionModel(respond), max_concurrency=1)
    tool.on_progress = lambda update: progress.append((update.completed, update.total))
    async with asyncio.timeout(5):
        summary = await tool.execute(
            None,
            "t",
            task_query="SELECT id FROM t WHERE id = 1",
            task_instruction="parent",
            key_columns=["id"],
            output_columns=["label"],
            enable_browser_tools=True,
            enable_nested_subagents=True,
        )
    assert "succeeded for 1 rows, failed for 0 rows" in summary
    assert await _rows(conn, "SELECT label FROM t ORDER BY id") == [{"label": "parent"}, {"label": "child"}]
    assert visits == ["https://example.com/parent", "https://example.com/child"]
    assert len(browsers) == 2 and all(browser.closed and browser._suspend_depth == 0 for browser in browsers)
    assert progress == [(0, 1), (1, 1)]


@pytest.mark.parametrize(
    "nested,with_registry,with_store",
    [(False, False, False), (False, False, True), (False, True, True), (True, False, True), (True, True, True)],
)
async def test_browser_bundle_and_message_offloading_policy(
    conn: SQLConnector, monkeypatch: pytest.MonkeyPatch, nested: bool, with_registry: bool, with_store: bool
) -> None:
    await conn.run_query_async("CREATE TABLE t(id INTEGER PRIMARY KEY, label VARCHAR)")
    await conn.run_query_async("INSERT INTO t VALUES (1,NULL)")
    instruction = "input " * 10000
    snapshot = "page content " * 10000
    truncate = nested and with_registry and with_store

    class SnapshotBrowser(WebBrowserTool):
        async def browser_navigate(self, url: str, tab: str | None = None) -> str:
            return snapshot

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        names = {tool.name for tool in info.function_tools}
        expected = BROWSER_TOOL_NAMES | {"extract_rows_from_documents", "add_canonical_name"}
        if nested:
            expected |= {"run_subagent_for_each_row"}
        if truncate:
            expected |= {"run_query"}
        assert names == expected
        prompt = next(
            part.content for message in messages for part in message.parts if isinstance(part, UserPromptPart)
        )
        assert isinstance(prompt, str)
        if truncate:
            assert prompt.startswith("[message_id=") and len(prompt) < len(instruction)
        else:
            assert prompt == instruction
        returns = [part for message in messages for part in message.parts if isinstance(part, ToolReturnPart)]
        if not returns:
            return ModelResponse(parts=[ToolCallPart("browser_navigate", {"url": "https://example.com"})])
        content = returns[-1].content
        assert isinstance(content, str)
        assert content.startswith("[message_id=") == with_store
        if truncate:
            assert len(content) < len(snapshot)
        else:
            assert content.endswith(snapshot)
        return ModelResponse(parts=[ToolCallPart("submit_answer", {"label": "DONE"})])

    monkeypatch.setattr(enrichment_module, "WebBrowserTool", SnapshotBrowser)
    registry = DataConnectorRegistry()
    registry.register(conn, alias="workspace")
    tool = RunSubagentForEachRowTool(
        conn,
        subagent_llm=FunctionModel(respond),
        registry=registry if with_registry else None,
        message_store=MessageStore(conn) if with_store else None,
    )
    summary = await tool.execute(
        None,
        "t",
        task_query="SELECT id FROM t",
        task_instruction=instruction,
        key_columns=["id"],
        output_columns=["label"],
        enable_browser_tools=True,
        enable_nested_subagents=nested,
    )
    assert "succeeded for 1 rows, failed for 0 rows" in summary
    if with_store:
        stored = await _rows(conn, "SELECT agent_id, kind, content FROM _internal.messages ORDER BY message_id")
        expected_messages = [("user_prompt", instruction)] if truncate else []
        expected_messages.append(("tool_return", snapshot))
        assert [(row["kind"], row["content"]) for row in stored] == expected_messages
        assert len({row["agent_id"] for row in stored}) == 1
        assert stored[0]["agent_id"].startswith("subagent:")
