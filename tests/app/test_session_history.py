import asyncio
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path
import sqlite3
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import BinaryContent, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.test import TestModel
from pydantic_ai.models.function import FunctionModel

from tabulaflow.agents.chat import ChatSession, CompactionConfig
from tabulaflow.agents.chat.history import encode_messages
from tabulaflow.app.session_store import SessionStore
from tabulaflow.data import DataConnectorRegistry
from tabulaflow.data.source import ManualReconnect


def _chat(store: SessionStore, *, compaction: CompactionConfig | None = None) -> ChatSession:
    chat = ChatSession(
        DataConnectorRegistry(),
        model="test",
        reasoning="medium",
        conversation_store=store.active_conversation,
        compaction=compaction,
    )
    chat._pydantic_ai_agent = cast(Any, Agent(TestModel(custom_output_text="FINAL_ANSWER:\nok")))
    return chat


@pytest.fixture(autouse=True)
def _disable_cost_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tabulaflow.agents.trace.compute_api_cost", lambda *args, **kwargs: 0)


async def test_resume_then_clear(tmp_path: Path) -> None:
    path = tmp_path / "session.sqlite"
    original: list[str | BinaryContent] = ["hello", BinaryContent(b"\xff", media_type="image/png")]
    with closing(SessionStore.create(path)) as store:
        store.add_registration("sales", ManualReconnect())
        async with _chat(store) as chat:
            await chat.run(original)
            chat.note_event("source changed")
            await chat.run("second")
            expected = chat._context_messages.copy()
    with closing(SessionStore.open(path)) as store:
        first, second = store.active_conversation.list_turns()
        assert first.user_input == original
        assert first.answer == second.answer == "ok"
        assert first.status == second.status == "completed"
        async with _chat(store) as restored:
            assert encode_messages(restored._context_messages) == encode_messages(expected)
            assert restored.last_usage == second.usage
            await restored.run("third")
            assert encode_messages(restored._transcript_messages).count("Conversation resumed on") == 1
            state = store.active_conversation.load_conversation()
            assert state is not None
            assert encode_messages(state.context) == encode_messages(restored._context_messages)
            assert "source changed" in encode_messages(restored._context_messages)
            previous = store.active_conversation
            await restored.reset_conversation()
            assert restored.last_usage is None
            assert previous.id != store.active_conversation.id
            assert len(previous.list_turns()) == 3
            assert store.active_conversation.list_turns() == []
            assert store.list_registrations() == {"sales": ManualReconnect()}
            state = store.active_conversation.load_conversation()
            assert state is not None and len(state.context) == 1
            await restored.run("new question")
    with closing(SessionStore.open(path)) as store:
        current = store.active_conversation
        assert [t.user_input for t in current.list_turns()] == ["new question"]
        store.select_conversation(previous.id)
        async with _chat(store) as resumed:
            assert "source changed" in encode_messages(resumed._context_messages)
            assert "new question" not in encode_messages(resumed._context_messages)
            await resumed.run("fourth")
            assert len(store.active_conversation.list_turns()) == 4
            assert len(current.list_turns()) == 1


async def test_restore_turn_without_model_messages(tmp_path: Path) -> None:
    with closing(SessionStore.create(tmp_path / "session.sqlite")) as store:
        assert store.active_conversation.load_conversation() is None
        store.active_conversation.start_turn("unfinished")
        async with _chat(store):
            assert store.active_conversation.list_turns()[0].user_input == "unfinished"


def test_read_frozen_session_payloads(tmp_path: Path) -> None:
    path = tmp_path / "session.sqlite"
    SessionStore.create(path).close()
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            INSERT INTO turns(conversation_id,status,started_at,finished_at,user_input)
            VALUES (1,'interrupted','2026-01-01T00:00:00Z','2026-01-01T00:01:00Z',
                '["inspect",{"data":"YWJj","media_type":"image/png","kind":"binary","identifier":"a9993e"}]');
            INSERT INTO messages(conversation_id,payload) VALUES
                (1,'{"kind":"response","parts":[{"part_kind":"tool-call","tool_name":"query","args":{},"tool_call_id":"abc"}]}'),
                (1,'{"kind":"request","parts":[{"part_kind":"tool-return","tool_name":"query","content":"ok","tool_call_id":"abc"}]}');
            UPDATE conversations SET checkpoint_message_id=1,
                checkpoint='[{"kind":"response","parts":[{"part_kind":"text","content":"summary"}]}]';
        """)
    with closing(SessionStore.open(path)) as store:
        (turn,) = store.active_conversation.list_turns()
        assert turn.status == "interrupted"
        attachment = turn.user_input[1]
        assert isinstance(attachment, BinaryContent) and attachment.data == b"abc"
        history = store.active_conversation.load_conversation()
        assert history is not None
        call, reply = history.transcript
        assert isinstance(call.parts[0], ToolCallPart) and call.parts[0].tool_call_id == "abc"
        assert isinstance(reply.parts[0], ToolReturnPart) and reply.parts[0].content == "ok"
        assert history.context[0].parts == [TextPart("summary")]
        assert history.context[1:] == [reply]


def test_checkpoint_and_tool_history(tmp_path: Path) -> None:
    path = tmp_path / "session.sqlite"
    call = ModelResponse(parts=[ToolCallPart("query", {}, "abc")])
    reply = ModelRequest(parts=[ToolReturnPart("query", "result", "abc")])
    summary = ModelResponse(parts=[TextPart("summary")])
    with closing(SessionStore.create(path)) as store:
        turn = store.active_conversation.start_turn("question")
        store.active_conversation.finish_turn(turn, [call, reply], status="interrupted", usage=None)
        store.active_conversation.save_checkpoint([summary], [summary])
        store.active_conversation.append_events([reply])
        store.active_conversation.save_checkpoint([summary], [summary])
        store.active_conversation.append_events([call])
    with closing(SessionStore.open(path)) as store:
        history = store.active_conversation.load_conversation()
        assert history is not None
        assert history.context == [summary, call]
        assert history.transcript == [call, reply, summary, reply, summary, call]
        original = store.active_conversation
        new = original.start_new([])
        assert new.load_conversation() is None
        turn = new.start_turn("other")
        with pytest.raises(ValueError, match="not running"):
            original.finish_turn(turn, [call], status="completed", usage=None)
        new.finish_turn(turn, [reply], status="completed", usage=None, checkpoint=[reply])
        assert original.load_conversation() == history


def test_migrate_preserves_sources_and_offline_answers(tmp_path: Path) -> None:
    path = tmp_path / "session.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""PRAGMA user_version=1;
        CREATE TABLE data_sources(id INTEGER PRIMARY KEY, alias TEXT UNIQUE NOT NULL, source TEXT NOT NULL);
        INSERT INTO data_sources(alias,source) VALUES ('db','{"kind":"manual"}');""")
    with closing(SessionStore.open(path)) as store:
        assert store.list_registrations() == {"db": ManualReconnect()}
        store.active_conversation.finish_turn(
            store.active_conversation.start_turn("question"),
            [],
            status="completed",
            answer="result",
            output_id="OUT1",
            usage=None,
        )
        store.active_conversation.start_turn("unfinished")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO messages(conversation_id, payload) SELECT active_conversation_id, '{}' FROM session")
    with closing(SessionStore.open(path)) as store:
        first, last = store.active_conversation.list_turns()
        assert first.answer == "result" and first.output_id == "OUT1"
        assert last.status == "running"
        with pytest.raises(ValueError):
            store.active_conversation.load_conversation()


async def test_storage_failure_does_not_publish(tmp_path: Path) -> None:
    path = tmp_path / "session.sqlite"
    with closing(SessionStore.create(path)) as store:
        async with _chat(store) as chat:
            old = chat._context_messages.copy()
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TRIGGER fail BEFORE INSERT ON messages BEGIN SELECT RAISE(ABORT,'full'); END")
            with pytest.raises(sqlite3.IntegrityError):
                await chat.run("question")
            assert store.active_conversation.list_turns()[0].status == "running"
            with pytest.raises(sqlite3.IntegrityError):
                await chat.reset_conversation()
            state = store.active_conversation.load_conversation()
            assert state is not None and chat._context_messages == old == state.context
            assert store.active_conversation.list_turns()


async def test_failure_before_agent_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with closing(SessionStore.create(tmp_path / "session.sqlite")) as store:
        async with _chat(store) as chat:
            monkeypatch.setattr(
                chat, "_compact_before_turn", AsyncMock(side_effect=[ValueError("private"), asyncio.CancelledError()])
            )
            with pytest.raises(ValueError):
                await chat.run("one")
            with pytest.raises(asyncio.CancelledError):
                await chat.run("two")
            first, second = store.active_conversation.list_turns()
            assert first.status == "failed" and first.error == "ValueError"
            assert second.status == "interrupted"


async def test_resume_after_compaction(tmp_path: Path) -> None:
    path = tmp_path / "session.sqlite"
    config = CompactionConfig(trigger_tokens=1000, target_tokens=800)
    with closing(SessionStore.create(path)) as store:
        async with _chat(store, compaction=config) as chat:
            await chat.run("first")
            await chat.run("next " * 1000)
            context = encode_messages(chat._context_messages)
            transcript = encode_messages(chat._transcript_messages)
            assert "tabulaflow.context-checkpoint" in context
            assert context != transcript
    with closing(SessionStore.open(path)) as store:
        async with _chat(store) as restored:
            assert encode_messages(restored._context_messages) == context
            assert encode_messages(restored._transcript_messages) == transcript
            await restored.run("continue")
            assert len(store.active_conversation.list_turns()) == 3


async def test_resume_after_stream_cancellation(tmp_path: Path) -> None:
    path = tmp_path / "session.sqlite"
    streaming = asyncio.Event()

    async def stream(messages: Any, info: Any) -> AsyncIterator[str]:
        yield "FINAL_ANSWER:\npartial"
        streaming.set()
        await asyncio.Event().wait()

    with closing(SessionStore.create(path)) as store:
        async with _chat(store) as chat:
            chat._pydantic_ai_agent = cast(Any, Agent(FunctionModel(stream_function=stream)))
            task = asyncio.create_task(chat.run("start"))
            await asyncio.wait_for(streaming.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    with closing(SessionStore.open(path)) as store:
        assert store.active_conversation.list_turns()[0].status == "interrupted"
        async with _chat(store) as restored:
            assert any(isinstance(m, ModelResponse) and m.state == "interrupted" for m in restored._context_messages)
            assert (await restored.run("continue")).text == "ok"


@pytest.mark.parametrize("parallel", [False, True])
async def test_resume_after_tool_cancellation(tmp_path: Path, parallel: bool) -> None:
    path = tmp_path / "session.sqlite"
    started = asyncio.Event()
    finished = asyncio.Event()

    async def quick_tool() -> str:
        finished.set()
        return "done"

    async def pending_tool() -> None:
        started.set()
        await asyncio.Event().wait()

    with closing(SessionStore.create(path)) as store:
        async with _chat(store) as chat:
            chat._pydantic_ai_agent = cast(
                Any, Agent(TestModel(), tools=[quick_tool, pending_tool] if parallel else [pending_tool])
            )
            task = asyncio.create_task(chat.run("start"))
            await asyncio.wait_for(started.wait(), timeout=5)
            if parallel:
                await asyncio.wait_for(finished.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert store.active_conversation.list_turns()[0].status == "interrupted"
            context = encode_messages(chat._context_messages)
    with closing(SessionStore.open(path)) as store:
        async with _chat(store) as restored:
            assert encode_messages(restored._context_messages) == context
            parts = [part for message in restored._context_messages for part in message.parts]
            calls = [part.tool_call_id for part in parts if isinstance(part, ToolCallPart)]
            returns = [part for part in parts if isinstance(part, ToolReturnPart)]
            assert calls and sorted(calls) == sorted(part.tool_call_id for part in returns)
            assert any(isinstance(m, ModelRequest) and m.state == "interrupted" for m in restored._context_messages)
            assert next(p for p in returns if p.tool_name == "pending_tool").outcome == "interrupted"
            if parallel:
                assert next(p for p in returns if p.tool_name == "quick_tool").content == "done"
            assert (await restored.run("continue")).text == "ok"
