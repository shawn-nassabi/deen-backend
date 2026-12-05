"""Tests for core.llm_response (DEE-72): text extraction from str / block-list
content, refusal detection, the stream collector and structured parsing.

Includes wire-level checks through httpx.MockTransport (no network) that the
pinned langchain-anthropic surfaces refusals the way the helper expects.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Literal
from unittest.mock import MagicMock

import anthropic
import httpx
import pytest
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from pydantic import BaseModel, ValidationError

from core.llm_response import (
    INCOMPLETE_ANSWER_NOTICE,
    LLM_EMPTY_MESSAGE,
    LLM_REFUSAL_MESSAGE,
    LLMEmptyResponseError,
    LLMNoAnswerError,
    LLMRefusalError,
    StreamTextCollector,
    answer_text,
    extract_text,
    is_refusal,
    parse_structured,
)

THINKING = {"type": "thinking", "thinking": "let me think", "signature": "sig"}


# ---------------------------------------------------------------------------
# extract_text
# ---------------------------------------------------------------------------

def test_extract_text_none_and_str():
    assert extract_text(None) == ""
    assert extract_text("  hi  ") == "  hi  "  # never strips
    assert extract_text("") == ""


def test_extract_text_lists():
    assert extract_text([]) == ""
    assert extract_text([THINKING, {"type": "text", "text": "Hello"}, {"type": "text", "text": " world"}]) == "Hello world"
    assert extract_text(["a", "b"]) == "ab"
    assert extract_text([{"type": "tool_use", "id": "t", "name": "x", "input": {}}]) == ""
    assert extract_text([SimpleNamespace(type="text", text="obj")]) == "obj"


def test_extract_text_messages_and_chunks():
    assert extract_text(AIMessage(content="plain")) == "plain"
    assert extract_text(AIMessage(content=[THINKING, {"type": "text", "text": "x"}])) == "x"
    assert extract_text(AIMessageChunk(content=[{"type": "text", "text": "c", "index": 1}])) == "c"
    assert extract_text(AIMessageChunk(content=[{"type": "thinking", "thinking": "t", "index": 0}])) == ""
    assert extract_text(SimpleNamespace(content="ns")) == "ns"


def test_extract_text_magicmock_content_is_empty():
    assert extract_text(MagicMock()) == ""
    assert extract_text(object()) == ""


# ---------------------------------------------------------------------------
# is_refusal / answer_text / parse_structured
# ---------------------------------------------------------------------------

def test_is_refusal():
    assert is_refusal(AIMessage(content="", response_metadata={"stop_reason": "refusal"}))
    assert not is_refusal(AIMessage(content="x", response_metadata={"stop_reason": "end_turn"}))
    assert not is_refusal(AIMessage(content="x"))
    assert not is_refusal(MagicMock())
    assert not is_refusal(SimpleNamespace(content="x"))
    assert not is_refusal(SimpleNamespace(content="x", response_metadata="nope"))
    assert not is_refusal(None)


def test_answer_text_ok_strips():
    assert answer_text(AIMessage(content="  ok \n")) == "ok"
    assert answer_text(AIMessage(content=[THINKING, {"type": "text", "text": " ok "}])) == "ok"


def test_answer_text_refusal_even_with_partial_text():
    with pytest.raises(LLMRefusalError):
        answer_text(AIMessage(content="partial", response_metadata={"stop_reason": "refusal"}))
    with pytest.raises(LLMRefusalError):
        answer_text(AIMessage(content=[], response_metadata={"stop_reason": "refusal"}))


def test_answer_text_blank():
    for content in ("", "   ", [], [THINKING]):
        with pytest.raises(LLMEmptyResponseError):
            answer_text(AIMessage(content=content))


def test_error_hierarchy():
    assert issubclass(LLMRefusalError, LLMNoAnswerError)
    assert issubclass(LLMEmptyResponseError, LLMNoAnswerError)
    assert issubclass(LLMNoAnswerError, RuntimeError)


class _Cat(BaseModel):
    category: Literal["A", "B"]


def test_parse_structured():
    assert parse_structured(AIMessage(content='{"category": "A"}'), _Cat) == _Cat(category="A")
    assert parse_structured(AIMessage(content=[{"type": "text", "text": '{"category": "B"}'}]), _Cat).category == "B"
    with pytest.raises(ValidationError):
        parse_structured(AIMessage(content='{"category": "C"}'), _Cat)
    with pytest.raises(ValidationError):
        parse_structured(AIMessage(content='{"category": "A"'), _Cat)
    with pytest.raises(LLMRefusalError):
        parse_structured(AIMessage(content='{"category": "A"}', response_metadata={"stop_reason": "refusal"}), _Cat)


def test_user_facing_strings():
    for s in (LLM_REFUSAL_MESSAGE, LLM_EMPTY_MESSAGE, INCOMPLETE_ANSWER_NOTICE):
        assert s.strip()
        assert s.isascii()
    assert INCOMPLETE_ANSWER_NOTICE.startswith("\n\n")
    assert "should not be relied on" in INCOMPLETE_ANSWER_NOTICE


# ---------------------------------------------------------------------------
# StreamTextCollector
# ---------------------------------------------------------------------------

def test_collector_mixed_thinking_and_text():
    c = StreamTextCollector()
    chunks = [
        AIMessageChunk(content=[{"type": "thinking", "thinking": "hm", "index": 0}]),
        AIMessageChunk(content="Hello"),
        AIMessageChunk(content=[{"type": "text", "text": " there", "index": 1}]),
        AIMessageChunk(content="", response_metadata={"stop_reason": "end_turn"}),
    ]
    out = [c.feed(ch) for ch in chunks]
    assert out == ["", "Hello", " there", ""]
    assert c.text == "Hello there"
    assert c.refused is False


def test_collector_refusal_final_chunk():
    c = StreamTextCollector()
    c.feed(AIMessageChunk(content="Part"))
    assert c.feed(AIMessageChunk(content="", response_metadata={"stop_reason": "refusal"})) == ""
    assert c.refused is True
    assert c.text == "Part"


def test_collector_plain_str_chunks():
    c = StreamTextCollector()
    assert c.feed("a") == "a"
    assert c.feed(None) == ""
    assert c.text == "a"


# ---------------------------------------------------------------------------
# Wire level: httpx.MockTransport through the pinned SDK + langchain-anthropic
# ---------------------------------------------------------------------------

def _model_with_transport(handler) -> ChatAnthropic:
    model = ChatAnthropic(model="claude-sonnet-5-5", api_key="offline", max_tokens=100, max_retries=0)
    client = anthropic.AsyncAnthropic(
        api_key="offline",
        base_url="https://mock.invalid",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    model.__dict__["_async_client"] = client
    return model


def _message_json(content, stop_reason):
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
        "content": content, "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 1},
    }


@pytest.mark.asyncio
async def test_wire_nonstream_refusal_empty_content():
    def handler(request):
        return httpx.Response(200, json=_message_json([], "refusal"))

    msg = await _model_with_transport(handler).ainvoke([HumanMessage(content="hi")])
    assert msg.response_metadata["stop_reason"] == "refusal"
    assert msg.content == []
    assert is_refusal(msg)
    assert extract_text(msg) == ""
    with pytest.raises(LLMRefusalError):
        answer_text(msg)


@pytest.mark.asyncio
async def test_wire_nonstream_refusal_partial_text():
    def handler(request):
        return httpx.Response(200, json=_message_json([{"type": "text", "text": "Part"}], "refusal"))

    msg = await _model_with_transport(handler).ainvoke([HumanMessage(content="hi")])
    assert msg.content == "Part"
    assert is_refusal(msg)
    with pytest.raises(LLMRefusalError):
        answer_text(msg)


@pytest.mark.asyncio
async def test_wire_nonstream_thinking_plus_text_is_list():
    def handler(request):
        return httpx.Response(200, json=_message_json(
            [{"type": "thinking", "thinking": "t", "signature": "s"}, {"type": "text", "text": "Answer"}],
            "end_turn",
        ))

    msg = await _model_with_transport(handler).ainvoke([HumanMessage(content="hi")])
    assert isinstance(msg.content, list)
    assert answer_text(msg) == "Answer"


def _sse(events) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def _stream_events(stop_reason: str):
    return [
        {"type": "message_start", "message": _message_json([], None)},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hmm"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hello"}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": " world"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]


async def _collect_stream(stop_reason: str):
    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse(_stream_events(stop_reason)))

    model = _model_with_transport(handler)
    chunks = [c async for c in model.astream([HumanMessage(content="hi")])]
    return chunks


@pytest.mark.asyncio
async def test_wire_stream_refusal_on_last_chunk():
    chunks = await _collect_stream("refusal")
    # Earlier chunks carry no stop_reason; the last (message_delta) does.
    assert all("stop_reason" not in (c.response_metadata or {}) for c in chunks[:-1])
    assert chunks[-1].response_metadata.get("stop_reason") == "refusal"
    assert chunks[-1].content == ""
    # Thinking deltas arrive as list content among str text chunks.
    assert any(isinstance(c.content, list) for c in chunks)
    collector = StreamTextCollector()
    for c in chunks:
        collector.feed(c)
    assert collector.text == "Hello world"
    assert collector.refused is True


@pytest.mark.asyncio
async def test_wire_stream_normal_end():
    chunks = await _collect_stream("end_turn")
    collector = StreamTextCollector()
    for c in chunks:
        collector.feed(c)
    assert collector.text == "Hello world"
    assert collector.refused is False
