from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Self

import pytest
from pydantic_ai.messages import ModelMessage, ModelRequest, UserPromptPart
from pydantic_ai.models import ModelRequestParameters, StreamedResponse
from pydantic_ai.models.test import TestModel as LocalModel

from tabulaflow.agents import llm
from tabulaflow.agents.chat import ChatSession
from tabulaflow.data.registry import DataConnectorRegistry


class _LocalClaude(LocalModel):
    def __init__(self) -> None:
        super().__init__(call_tools=[], custom_output_text="ANSWER: hello")
        self._system = "claude-agent"
        self.ids: list[str | None] = []
        self.entered = 0
        self.closed = 0

    async def __aenter__(self) -> Self:
        self.entered += 1
        return self

    async def __aexit__(self, *args: Any) -> None:
        self.closed += 1

    @asynccontextmanager
    async def request_stream(
        self, messages: list[ModelMessage], *args: Any, **kwargs: Any
    ) -> AsyncIterator[StreamedResponse]:
        self.ids.append(messages[-1].conversation_id)
        async with super().request_stream(messages, *args, **kwargs) as stream:
            yield stream


async def test_conversation_owns_its_model(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[_LocalClaude] = []

    def build(name: str) -> LocalModel:
        if name != "claude-agent:sonnet":
            return LocalModel(call_tools=[], custom_output_text="ANSWER: other")
        created.append(_LocalClaude())
        return created[-1]

    monkeypatch.setattr(llm, "_build_base", build)
    name = "claude-agent:sonnet"
    async with ChatSession(DataConnectorRegistry(), model=name, reasoning="medium", subagent_model=name) as chat:
        assert chat.resolve_api_keys() == (None, None)
        assert len(created) == 1
        first = created[0]
        assert llm._resolve_base(name) is not first

        async def change(model: str) -> None:
            await chat.activate_llm_profile(
                model=model,
                reasoning="medium",
                subagent_model="test",
                subagent_reasoning="low",
                use_apply_patch=chat.use_apply_patch,
            )

        await chat.run("first")
        chat.set_fanout_concurrency(4)
        await change(name)
        await chat.run("second")
        assert first.entered == 1 and first.closed == 0
        assert len(first.ids) == 2 and first.ids[0] is not None and first.ids[0] == first.ids[1]
        await change("openai:mock")
        assert first.closed == 1
        await chat.run("intervening")
        await change(name)
        await chat.run("back")
        last = created[-1]
        assert last is not first and last.ids == [first.ids[0]]
        await chat.reset_conversation()
        assert last.closed == 1
        await chat.run("fresh")
        assert last.ids[-1] != first.ids[0]
    assert last.entered == last.closed == 2


async def test_close_during_turn_leaves_resources_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm, "_build_base", lambda name: _LocalClaude())
    closed = asyncio.Event()
    async with ChatSession(DataConnectorRegistry(), model="claude-agent:sonnet", reasoning="medium") as chat:
        chat._resources.callback(closed.set)
        turn = chat.run_stream("hello")
        await anext(turn)
        with pytest.raises(RuntimeError, match="cannot close"):
            await chat.aclose()
        assert not closed.is_set()
        async for _ in turn:
            pass
    assert closed.is_set()


async def test_stream_timeout_resets_on_progress() -> None:
    async def events() -> AsyncIterator[int]:
        for i in range(5):
            await asyncio.sleep(0.03)
            yield i

    assert [event async for event in llm._TimedStream(events(), 0.1)] == list(range(5))


@pytest.mark.parametrize("streaming", [True, False])
async def test_stalled_local_request_is_cancelled(streaming: bool) -> None:
    stopped = asyncio.Event()

    class Stalled(_LocalClaude):
        async def request(self, *args: Any, **kwargs: Any) -> Any:
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        @asynccontextmanager
        async def request_stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            async with super().request_stream(*args, **kwargs) as stream:

                async def events() -> AsyncIterator[Any]:
                    yield object()
                    await self.request()

                stream._event_iterator = events()
                yield stream

    wrapped = llm._make_model(Stalled())
    params = ModelRequestParameters()
    messages: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content="hello")])]
    with pytest.raises(TimeoutError):
        if streaming:
            async with wrapped.request_stream(messages, {"timeout": 0.05}, params) as stream:
                iterator = aiter(stream)
                await anext(iterator)
                await anext(iterator)
        else:
            await wrapped.request(messages, {"timeout": 0.05}, params)
    assert stopped.is_set()
