"""Refusal / empty-output / list-content handling across LLM call sites (DEE-72).

Task 2 scope: fiqh modules, classification, translator, enhancer, legacy
generation, the memory agents, summary and primer services. Every model is a
fake; no network.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk

from core.llm_response import (
    INCOMPLETE_ANSWER_NOTICE,
    LLM_EMPTY_MESSAGE,
    LLM_REFUSAL_MESSAGE,
)
from modules.fiqh.sea import SEAResult

THINKING = {"type": "thinking", "thinking": "t", "signature": "s"}


def _refusal(content=None) -> AIMessage:
    return AIMessage(content=content if content is not None else [], response_metadata={"stop_reason": "refusal"})


def _empty() -> AIMessage:
    return AIMessage(content="", response_metadata={"stop_reason": "end_turn"})


def _listmsg(text: str) -> AIMessage:
    return AIMessage(content=[THINKING, {"type": "text", "text": text}], response_metadata={"stop_reason": "end_turn"})


class _FakeModel:
    """invoke / ainvoke return `response`; stream / astream yield `chunks`."""

    def __init__(self, response=None, chunks=None):
        self.response = response
        self.chunks = chunks or []
        self.calls = 0

    def bind(self, **kwargs):
        return self

    def invoke(self, messages, *a, **k):
        self.calls += 1
        return self.response

    async def ainvoke(self, messages, *a, **k):
        self.calls += 1
        return self.response

    def stream(self, messages, *a, **k):
        self.calls += 1
        yield from self.chunks

    async def astream(self, messages, *a, **k):
        self.calls += 1
        for c in self.chunks:
            yield c


def _docs():
    return [
        {"chunk_id": "c1", "page_content": "Ruling one.", "metadata": {"source_book": "Islamic Laws", "ruling_number": "1"}},
        {"chunk_id": "c2", "page_content": "Ruling two.", "metadata": {"source_book": "Islamic Laws", "ruling_number": "2"}},
    ]


def _sea():
    return SEAResult(findings=[], verdict="INSUFFICIENT", confirmed_facts=["f"], gaps=["g"])


NO_ANSWER = [pytest.param(_refusal(), id="refusal-empty"),
             pytest.param(_refusal("partial"), id="refusal-partial"),
             pytest.param(_empty(), id="empty")]


# ---------------------------------------------------------------------------
# Fiqh generator
# ---------------------------------------------------------------------------

class TestFiqhGenerator:
    @pytest.mark.parametrize("response", NO_ANSWER)
    def test_sync_no_answer(self, monkeypatch, response):
        from modules.fiqh import generator as g

        monkeypatch.setattr(g.chat_models, "get_generator_model", lambda: _FakeModel(response))
        out = g.generate_answer("q", _docs(), _sea(), True)
        assert out == g.GENERATION_FAILED_MESSAGE + g.FATWA_DISCLAIMER
        assert "## Sources" not in out

    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", NO_ANSWER)
    async def test_async_no_answer(self, monkeypatch, response):
        from modules.fiqh import generator as g

        monkeypatch.setattr(g.chat_models, "get_generator_model", lambda: _FakeModel(response))
        out = await g.agenerate_answer("q", _docs(), _sea(), False)
        assert out == g.GENERATION_FAILED_MESSAGE + g.FATWA_DISCLAIMER
        assert "## Sources" not in out
        assert g.INSUFFICIENT_WARNING not in out

    @pytest.mark.asyncio
    async def test_list_content(self, monkeypatch):
        from modules.fiqh import generator as g

        monkeypatch.setattr(g.chat_models, "get_generator_model", lambda: _FakeModel(_listmsg("Answer [1].")))
        out = await g.agenerate_answer("q", _docs(), _sea(), True)
        assert out.startswith("Answer [1].")
        assert "## Sources" in out and out.endswith(g.FATWA_DISCLAIMER)

    def test_generation_failed_message_has_no_disclaimer(self):
        from modules.fiqh import generator as g

        assert g.FATWA_DISCLAIMER not in g.GENERATION_FAILED_MESSAGE
        assert g.GENERATION_FAILED_MESSAGE.startswith("I was unable to generate an answer")


# ---------------------------------------------------------------------------
# Decomposer / filter / refiner keep their fallbacks
# ---------------------------------------------------------------------------

class TestFiqhHelpers:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", NO_ANSWER)
    async def test_decomposer(self, monkeypatch, response):
        from modules.fiqh import decomposer as d

        monkeypatch.setattr(d.chat_models, "get_classifier_model", lambda: _FakeModel(response))
        assert d.decompose_query("orig") == ["orig"]
        assert await d.adecompose_query("orig") == ["orig"]

    @pytest.mark.asyncio
    async def test_decomposer_list_content(self, monkeypatch):
        from modules.fiqh import decomposer as d

        monkeypatch.setattr(d.chat_models, "get_classifier_model", lambda: _FakeModel(_listmsg('["a", "b"]')))
        assert d.decompose_query("orig") == ["a", "b"]
        assert await d.adecompose_query("orig") == ["a", "b"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", NO_ANSWER)
    async def test_filter(self, monkeypatch, response):
        from modules.fiqh import filter as f

        monkeypatch.setattr(f.chat_models, "get_generator_model", lambda: _FakeModel(response))
        assert f.filter_evidence("q", _docs()) == _docs()
        assert await f.afilter_evidence("q", _docs()) == _docs()

    @pytest.mark.asyncio
    async def test_filter_list_content(self, monkeypatch):
        from modules.fiqh import filter as f

        monkeypatch.setattr(f.chat_models, "get_generator_model", lambda: _FakeModel(_listmsg('["c2"]')))
        assert [d["chunk_id"] for d in f.filter_evidence("q", _docs())] == ["c2"]
        assert [d["chunk_id"] for d in await f.afilter_evidence("q", _docs())] == ["c2"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", NO_ANSWER)
    async def test_refiner(self, monkeypatch, response):
        from modules.fiqh import refiner as r

        monkeypatch.setattr(r.chat_models, "get_generator_model", lambda: _FakeModel(response))
        assert r.refine_query("orig", _sea(), []) == ["orig"]
        assert await r.arefine_query("orig", _sea(), []) == ["orig"]

    @pytest.mark.asyncio
    async def test_refiner_list_content(self, monkeypatch):
        from modules.fiqh import refiner as r

        monkeypatch.setattr(r.chat_models, "get_generator_model", lambda: _FakeModel(_listmsg('["x"]')))
        assert r.refine_query("orig", _sea(), []) == ["x"]
        assert await r.arefine_query("orig", _sea(), []) == ["x"]


# ---------------------------------------------------------------------------
# Intent / legacy classifiers
# ---------------------------------------------------------------------------

class TestClassificationModule:
    @pytest.mark.asyncio
    async def test_refusal_choices(self, monkeypatch):
        from modules.classification import classifier as c

        monkeypatch.setattr(c.chat_models, "get_classifier_model", lambda: _FakeModel(_refusal()))
        assert c.classify_fiqh_query("q") is True
        assert await c.aclassify_fiqh_query("q") is True
        assert c.classify_non_islamic_query("q") is False
        assert await c.aclassify_non_islamic_query("q") is False
        assert await c.aclassify_intent("q") == "islamic"

    @pytest.mark.asyncio
    async def test_list_content(self, monkeypatch):
        from modules.classification import classifier as c

        monkeypatch.setattr(c.chat_models, "get_classifier_model", lambda: _FakeModel(_listmsg("true")))
        assert c.classify_fiqh_query("q") is True
        assert await c.aclassify_non_islamic_query("q") is True
        monkeypatch.setattr(c.chat_models, "get_classifier_model", lambda: _FakeModel(_listmsg(" Casual ")))
        assert await c.aclassify_intent("q") == "casual"


# ---------------------------------------------------------------------------
# Translator / enhancer
# ---------------------------------------------------------------------------

class TestTranslatorEnhancer:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", NO_ANSWER)
    async def test_translator_returns_original(self, monkeypatch, response):
        from modules.translation import translator as t

        monkeypatch.setattr(t.chat_models, "get_translator_model", lambda: _FakeModel(response))
        assert t.translate_to_english("Salam", "arabic") == "Salam"
        assert await t.atranslate_to_english("Salam", "arabic") == "Salam"

    @pytest.mark.asyncio
    async def test_translator_list_content(self, monkeypatch):
        from modules.translation import translator as t

        monkeypatch.setattr(t.chat_models, "get_translator_model", lambda: _FakeModel(_listmsg(" Peace ")))
        assert t.translate_to_english("Salam", "arabic") == "Peace"
        assert await t.atranslate_to_english("Salam", "arabic") == "Peace"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", NO_ANSWER)
    async def test_enhancer_returns_input(self, monkeypatch, response):
        from modules.enhancement import enhancer as e

        monkeypatch.setattr(e.chat_models, "get_enhancer_model", lambda: _FakeModel(response))
        assert e.enhance_query("orig q") == "orig q"
        assert await e.aenhance_query("orig q") == "orig q"
        args = ("selected", "ctx", "tree", "lesson", "summary")
        assert e.enhance_elaboration_query(*args) == "selected"
        assert await e.aenhance_elaboration_query(*args) == "selected"

    @pytest.mark.asyncio
    async def test_enhancer_list_content(self, monkeypatch):
        from modules.enhancement import enhancer as e

        monkeypatch.setattr(e.chat_models, "get_enhancer_model", lambda: _FakeModel(_listmsg("better q")))
        assert e.enhance_query("orig") == "better q"
        assert await e.aenhance_query("orig") == "better q"


# ---------------------------------------------------------------------------
# Legacy generation (modules/generation)
# ---------------------------------------------------------------------------

class TestLegacyGeneration:
    def test_generate_response(self, monkeypatch):
        from modules.generation import generator as gen

        monkeypatch.setattr(gen.chat_models, "get_generator_model", lambda: _FakeModel(_refusal("x")))
        assert gen.generate_response("q", []) == LLM_REFUSAL_MESSAGE
        monkeypatch.setattr(gen.chat_models, "get_generator_model", lambda: _FakeModel(_empty()))
        assert gen.generate_response("q", []) == LLM_EMPTY_MESSAGE
        monkeypatch.setattr(gen.chat_models, "get_generator_model", lambda: _FakeModel(_listmsg(" ok ")))
        assert gen.generate_response("q", []) == "ok"

    @staticmethod
    def _chunks(*texts, stop_reason="end_turn"):
        out = [AIMessageChunk(content=[{"type": "thinking", "thinking": "t", "index": 0}])]
        out += [AIMessageChunk(content=t) for t in texts]
        out.append(AIMessageChunk(content="", response_metadata={"stop_reason": stop_reason}))
        return out

    @pytest.mark.asyncio
    async def test_elaboration_streams(self, monkeypatch):
        from modules.generation import stream_generator as sg

        args = ("sel", "ctx", "tree", "lesson", "summary", [])
        cases = [
            (self._chunks("Hello", " there"), ["Hello", " there"]),
            (self._chunks(stop_reason="refusal"), [LLM_REFUSAL_MESSAGE]),
            (self._chunks(), [LLM_EMPTY_MESSAGE]),
            (self._chunks("Part", stop_reason="refusal"), ["Part", INCOMPLETE_ANSWER_NOTICE]),
        ]
        for chunks, expected in cases:
            monkeypatch.setattr(sg.chat_models, "get_generator_model", lambda c=chunks: _FakeModel(chunks=c))
            sync_out = list(sg.generate_elaboration_response_stream(*args))
            async_out = [t async for t in sg.agenerate_elaboration_response_stream(*args)]
            assert sync_out == expected
            assert async_out == expected
            assert all(isinstance(t, str) and t for t in sync_out)

    def test_generate_response_stream(self, monkeypatch):
        from modules.generation import stream_generator as sg

        monkeypatch.setattr(sg, "make_history", lambda sid: SimpleNamespace(messages=[]))
        monkeypatch.setattr(sg, "trim_history", lambda h: None)
        monkeypatch.setattr(sg.chat_models, "get_generator_model",
                            lambda: _FakeModel(chunks=self._chunks("A", stop_reason="refusal")))
        assert list(sg.generate_response_stream("q", [], "s1")) == ["A", INCOMPLETE_ANSWER_NOTICE]


# ---------------------------------------------------------------------------
# Memory agents
# ---------------------------------------------------------------------------

class TestMemoryAgents:
    @pytest.mark.asyncio
    async def test_universal_memory_agent_refusal_falls_back(self):
        from agents.core.universal_memory_agent import InteractionType, UniversalMemoryAgent

        agent = object.__new__(UniversalMemoryAgent)
        agent.llm = _FakeModel(_refusal('{"should_update_memory": true, "new_notes": [1]}'))
        prompt = MagicMock()
        prompt.format_messages.return_value = []
        agent._get_prompt_for_interaction_type = lambda it: prompt
        agent._format_memory_for_context = lambda p: ""
        agent._format_interaction_data = lambda it, d: ""
        result = await agent._analyze_universal_interaction(MagicMock(), InteractionType.CHAT, {}, {})
        assert result["should_update_memory"] is False
        assert result["new_notes"] == []

    @pytest.mark.asyncio
    async def test_universal_memory_agent_list_content(self):
        from agents.core.universal_memory_agent import InteractionType, UniversalMemoryAgent

        agent = object.__new__(UniversalMemoryAgent)
        agent.llm = _FakeModel(_listmsg('{"should_update_memory": true, "new_notes": []}'))
        prompt = MagicMock()
        prompt.format_messages.return_value = []
        agent._get_prompt_for_interaction_type = lambda it: prompt
        agent._format_memory_for_context = lambda p: ""
        agent._format_interaction_data = lambda it, d: ""
        result = await agent._analyze_universal_interaction(MagicMock(), InteractionType.CHAT, {}, {})
        assert result == {"should_update_memory": True, "new_notes": []}

    @pytest.mark.asyncio
    async def test_memory_consolidator_refusal_falls_back(self):
        from agents.core.memory_consolidator import MemoryConsolidator

        consolidator = object.__new__(MemoryConsolidator)
        consolidator.llm = _FakeModel(_refusal('{"consolidated_memory": {}}'))
        sentinel = {"fallback": True}
        consolidator._fallback_consolidation = AsyncMock(return_value=sentinel)
        memory_data = {"categories": {"learning_notes": []}}
        assert await consolidator._llm_consolidate_memory(memory_data, "test") is sentinel

    @pytest.mark.asyncio
    async def test_memory_consolidator_list_content(self):
        from agents.core.memory_consolidator import MemoryConsolidator

        consolidator = object.__new__(MemoryConsolidator)
        consolidator.llm = _FakeModel(_listmsg('{"consolidated_memory": {"a": 1}}'))
        consolidator._fallback_consolidation = AsyncMock()
        memory_data = {"categories": {"learning_notes": []}}
        assert await consolidator._llm_consolidate_memory(memory_data, "test") == {"consolidated_memory": {"a": 1}}


# ---------------------------------------------------------------------------
# Summary service
# ---------------------------------------------------------------------------

class TestSummaryService:
    def _setup(self, monkeypatch, response):
        import services.summary_service as summary_service
        from core import chat_models, memory
        from langchain_core.messages import HumanMessage

        store: dict = {}

        class _Redis:
            async def get(self, k): return store.get(k)
            async def set(self, k, v, ex=None): store[k] = v
            async def incr(self, k):
                store[k] = int(store.get(k, 0)) + 1
                return store[k]
            async def expire(self, k, ttl): return True
            async def exists(self, k): return 1 if k in store else 0

        msgs = []
        for i in range(8):
            msgs += [HumanMessage(content=f"q{i}"), AIMessage(content=f"a{i}")]

        class _Hist:
            async def aget_messages(self): return list(msgs)

        monkeypatch.delenv("HISTORY_SUMMARY", raising=False)
        monkeypatch.setattr(memory, "USE_REDIS", True)
        monkeypatch.setattr(memory, "_get_async_redis", lambda: _Redis())
        monkeypatch.setattr(memory, "amake_history", lambda sid: _Hist())
        monkeypatch.setattr(chat_models, "get_enhancer_model", lambda: _FakeModel(response))
        return summary_service, store

    @pytest.mark.asyncio
    async def test_refusal_stores_nothing_but_records_usage(self, monkeypatch):
        from core.token_telemetry import reset_usage_accumulator, restore_usage_accumulator, snapshot_usage

        response = AIMessage(content="Summary text", response_metadata={
            "stop_reason": "refusal", "usage": {"input_tokens": 50, "output_tokens": 2}})
        summary_service, store = self._setup(monkeypatch, response)
        token = reset_usage_accumulator()
        try:
            await summary_service.refresh_session_summary("s1")
            usage = snapshot_usage()
        finally:
            restore_usage_accumulator(token)
        assert summary_service._summary_key("s1") not in store
        assert usage["history_summarizer"]["calls"] == 1

    @pytest.mark.asyncio
    async def test_list_content_stored(self, monkeypatch):
        summary_service, store = self._setup(monkeypatch, _listmsg("Earlier: patience."))
        await summary_service.refresh_session_summary("s1")
        assert store[summary_service._summary_key("s1")] == b"Earlier: patience."


# ---------------------------------------------------------------------------
# Primer service
# ---------------------------------------------------------------------------

class TestPrimerService:
    def _service(self, monkeypatch, model):
        import services.primer_service as ps

        svc = object.__new__(ps.PrimerService)
        svc.db = MagicMock()
        svc._fetch_lesson_content = lambda lesson_id: []
        svc._format_lesson_content = lambda pages: ""
        monkeypatch.setattr(ps, "primers_model", model)
        lesson = SimpleNamespace(id=1, title="T", baseline_primer_bullets=["b"])
        return svc, lesson

    @pytest.mark.asyncio
    async def test_generate_refusal_gives_no_bullets(self, monkeypatch):
        good = json.dumps({"personalized_bullets": ["one", "two"]})
        svc, lesson = self._service(monkeypatch, _FakeModel(_refusal(good)))
        assert await svc._generate_bullets_with_llm(lesson, {}) == []

    @pytest.mark.asyncio
    async def test_generate_list_content(self, monkeypatch):
        good = json.dumps({"personalized_bullets": ["one", "two"]})
        svc, lesson = self._service(monkeypatch, _FakeModel(_listmsg(good)))
        assert await svc._generate_bullets_with_llm(lesson, {}) == ["one", "two"]

    @pytest.mark.asyncio
    async def test_stream_chunks_are_str_and_refusal_gives_no_bullets(self, monkeypatch):
        good = json.dumps({"personalized_bullets": ["one", "two"]})
        chunks = [
            AIMessageChunk(content=[{"type": "thinking", "thinking": "t", "index": 0}]),
            AIMessageChunk(content=good[:10]),
            AIMessageChunk(content=[{"type": "text", "text": good[10:], "index": 1}]),
            AIMessageChunk(content="", response_metadata={"stop_reason": "refusal"}),
        ]
        svc, lesson = self._service(monkeypatch, _FakeModel(chunks=chunks))
        events = [e async for e in svc._stream_bullets_with_llm(lesson, {})]
        llm_chunks = [e for e in events if e["type"] == "llm_chunk"]
        assert [e["content"] for e in llm_chunks] == [good[:10], good[10:]]
        assert all(isinstance(e["content"], str) for e in llm_chunks)
        assert [e for e in events if e["type"] == "bullet"] == []

    @pytest.mark.asyncio
    async def test_stream_normal_gives_bullets(self, monkeypatch):
        good = json.dumps({"personalized_bullets": ["one", "two"]})
        chunks = [AIMessageChunk(content=[{"type": "thinking", "thinking": "t", "index": 0}]),
                  AIMessageChunk(content=good)]
        svc, lesson = self._service(monkeypatch, _FakeModel(chunks=chunks))
        events = [e async for e in svc._stream_bullets_with_llm(lesson, {})]
        assert [e["content"] for e in events if e["type"] == "bullet"] == ["one", "two"]


# ===========================================================================
# Task 3: chat agent and pipelines
# ===========================================================================

import re
from contextlib import ExitStack
from unittest.mock import patch

from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from agents.prompts.agent_prompts import (
    EARLY_EXIT_CASUAL,
    EARLY_EXIT_FIQH_UNAVAILABLE,
    EARLY_EXIT_NON_ISLAMIC,
)
from modules.fiqh.classifier import CLASSIFICATION_FAILED

SONNET_55 = "claude-sonnet-5-5"


def _make_agent(model_id: str = SONNET_55, temperature: float = 0.7):
    from agents.config.agent_config import AgentConfig, ModelConfig
    from agents.core.chat_agent import ChatAgent

    return ChatAgent(AgentConfig(model=ModelConfig(agent_model=model_id, temperature=temperature)))


def _agent_payload(agent, messages) -> dict:
    bound = agent.llm  # RunnableBinding from bind_tools
    return bound.bound._get_request_payload(messages, **bound.kwargs)


class _ScriptedPlanner:
    """Stand-in for the bound planner: returns scripted responses in order and
    records the messages it was sent."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.seen = []

    def bind_tools(self, tools, **kwargs):
        return self

    async def ainvoke(self, messages, *a, **k):
        self.seen.append(list(messages))
        if not self.responses:
            raise AssertionError("planner called more times than scripted")
        return self.responses.pop(0)


class _NeverCalledPlanner:
    calls = 0

    def __init__(self, *a, **k):
        pass

    def bind_tools(self, tools, **kwargs):
        return self

    async def ainvoke(self, messages, *a, **k):
        type(self).calls += 1
        raise AssertionError("agent LLM must not be called")


def _tool_call_msg(content=None):
    return AIMessage(
        content=content if content is not None else "",
        tool_calls=[{"name": "retrieve_shia_documents_tool", "args": {"query": "patience", "num_documents": 3},
                     "id": "toolu_1", "type": "tool_call"}],
        response_metadata={"stop_reason": "tool_use"},
    )


def _sse_events(chunks):
    text = "".join(c.decode() if isinstance(c, bytes) else c for c in chunks)
    events = []
    for raw in re.split(r"\n\n+", text):
        etype, data = None, ""
        for line in raw.split("\n"):
            if line.startswith("event:"):
                etype = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
        if etype:
            events.append((etype, json.loads(data) if data else {}))
    return events


async def _drain(response):
    return _sse_events([c async for c in response.body_iterator])


# ---------------------------------------------------------------------------
# Agent constructor payloads
# ---------------------------------------------------------------------------

class TestAgentPayload:
    @pytest.mark.parametrize("model_id,thinking,effort", [
        ("claude-sonnet-5-5", {"type": "between_tools"}, "high"),
        ("claude-haiku-5-5", {"type": "disabled"}, "medium"),
    ])
    def test_5_5_agent(self, model_id, thinking, effort):
        payload = _agent_payload(_make_agent(model_id), [HumanMessage(content="hi")])
        assert payload["thinking"] == thinking
        assert payload["output_config"] == {"effort": effort}
        assert "temperature" not in payload
        assert "tool_choice" not in payload
        assert len(payload["tools"]) == 5
        assert payload["max_tokens"] == 4096

    @pytest.mark.parametrize("model_id", ["claude-sonnet-4-6", "claude-haiku-4-5-20251001"])
    def test_legacy_agent_keeps_temperature(self, model_id):
        payload = _agent_payload(_make_agent(model_id, temperature=0.7), [HumanMessage(content="hi")])
        assert payload["temperature"] == 0.7
        assert "thinking" not in payload and "output_config" not in payload
        assert "tool_choice" not in payload
        assert len(payload["tools"]) == 5

    def test_unknown_agent_model_gets_nothing_extra(self):
        payload = _agent_payload(_make_agent("claude-opus-4-6"), [HumanMessage(content="hi")])
        for key in ("temperature", "thinking", "output_config", "tool_choice"):
            assert key not in payload

    @pytest.mark.asyncio
    async def test_second_iteration_is_prefix_extension_with_thinking_blocks(self, monkeypatch):
        """The agent loop stays append-only (DEE-60) when the AI message holds
        thinking + tool_use blocks: iteration 2's rendered request extends
        iteration 1's (cache_control markers aside), thinking block first,
        signature kept."""
        from agents.state.chat_state import create_initial_state

        monkeypatch.delenv("AGENT_CACHE_V2", raising=False)
        agent = _make_agent(SONNET_55)
        real_bound = agent.llm
        ai = AIMessage(
            content=[
                {"type": "thinking", "thinking": "Need Shia hadith.", "signature": "sig-abc"},
                {"type": "tool_use", "id": "toolu_1", "name": "retrieve_shia_documents_tool",
                 "input": {"query": "patience", "num_documents": 3}},
            ],
            tool_calls=[{"name": "retrieve_shia_documents_tool", "args": {"query": "patience", "num_documents": 3},
                         "id": "toolu_1", "type": "tool_call"}],
            response_metadata={"stop_reason": "tool_use"},
        )
        planner = _ScriptedPlanner([ai, AIMessage(content="done", response_metadata={"stop_reason": "end_turn"})])
        agent.llm = planner

        state = create_initial_state(user_query="patience?", session_id="s1")
        state = await agent._agent_node(state)
        state["messages"].append(ToolMessage(content='{"source": "shia", "documents": []}',
                                             tool_call_id="toolu_1", name="retrieve_shia_documents_tool"))
        state = await agent._agent_node(state)

        def strip_cc(obj):
            if isinstance(obj, dict):
                return {k: strip_cc(v) for k, v in obj.items() if k != "cache_control"}
            if isinstance(obj, list):
                return [strip_cc(v) for v in obj]
            return obj

        p1 = strip_cc(real_bound.bound._get_request_payload(planner.seen[0], **real_bound.kwargs))
        p2 = strip_cc(real_bound.bound._get_request_payload(planner.seen[1], **real_bound.kwargs))
        assert p1["system"] == p2["system"]
        assert p1["tools"] == p2["tools"]
        n = len(p1["messages"])
        assert p2["messages"][:n] == p1["messages"]
        assistant = p2["messages"][n]
        assert assistant["role"] == "assistant"
        assert assistant["content"][0] == {"type": "thinking", "thinking": "Need Shia hadith.", "signature": "sig-abc"}
        assert assistant["content"][1]["type"] == "tool_use"
        assert "tool_choice" not in p2

    @pytest.mark.asyncio
    async def test_filter_spurious_drops_empty_list_but_keeps_thinking(self, monkeypatch):
        from agents.state.chat_state import create_initial_state

        monkeypatch.delenv("AGENT_CACHE_V2", raising=False)
        agent = _make_agent(SONNET_55)
        planner = _ScriptedPlanner([AIMessage(content="ok", response_metadata={"stop_reason": "end_turn"})])
        agent.llm = planner
        thinking_only = AIMessage(content=[{"type": "thinking", "thinking": "x", "signature": "s"}])
        state = create_initial_state(
            user_query="q", session_id="s1",
            initial_messages=[HumanMessage(content="earlier"), AIMessage(content=[]), thinking_only],
        )
        await agent._agent_node(state)
        sent = planner.seen[0]
        assert not any(isinstance(m, AIMessage) and m.content == [] for m in sent)
        assert any(m is thinking_only for m in sent)


# ---------------------------------------------------------------------------
# Classification node and router
# ---------------------------------------------------------------------------

def _router():
    from agents.core.chat_agent import ChatAgent

    return object.__new__(ChatAgent)._route_after_fiqh_check


class TestClassificationRouting:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["returns_failed", "raises"])
    async def test_node_sets_failed(self, monkeypatch, mode):
        from agents.core.chat_agent import ChatAgent
        from agents.state.chat_state import create_initial_state
        import modules.classification.classifier as intent_mod
        import modules.fiqh.classifier as fiqh_mod

        async def intent(q, s=None):
            return "islamic"

        async def fiqh(q):
            if mode == "raises":
                raise RuntimeError("boom")
            return CLASSIFICATION_FAILED

        monkeypatch.setattr(intent_mod, "aclassify_intent", intent)
        monkeypatch.setattr(fiqh_mod, "aclassify_fiqh_query", fiqh)
        agent = object.__new__(ChatAgent)
        result = await agent._fiqh_classification_node(create_initial_state("q", "s"))
        assert result["fiqh_category"] == CLASSIFICATION_FAILED
        assert result["is_fiqh"] is False
        assert result["errors"]

    @pytest.mark.parametrize("category,route", [
        ("VALID_OBVIOUS", "fiqh"), ("VALID_SMALL", "fiqh"), ("VALID_LARGE", "fiqh"), ("VALID_REASONER", "fiqh"),
        ("OUT_OF_SCOPE_FIQH", "continue"),
        ("UNETHICAL", "exit"), (CLASSIFICATION_FAILED, "exit"), ("", "exit"), ("SOMETHING_NEW", "exit"),
    ])
    def test_router_allowlist(self, category, route):
        from agents.state.chat_state import create_initial_state

        s = create_initial_state("q", "s")
        s["fiqh_category"] = category
        assert _router()(s) == route

    @pytest.mark.asyncio
    async def test_early_exit_node_failed_message(self):
        from agents.core.chat_agent import ChatAgent
        from agents.state.chat_state import create_initial_state

        s = create_initial_state("q", "s")
        s["fiqh_category"] = CLASSIFICATION_FAILED
        out = await object.__new__(ChatAgent)._check_early_exit_node(s)
        assert out == {"final_response": EARLY_EXIT_FIQH_UNAVAILABLE, "early_exit_message": EARLY_EXIT_FIQH_UNAVAILABLE}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("flags,expected", [
        ({"is_casual": True}, EARLY_EXIT_CASUAL),
        ({"is_non_islamic": True}, EARLY_EXIT_NON_ISLAMIC),
        ({"fiqh_category": "UNETHICAL"},
         "I'm unable to answer this question as it involves something harmful or unethical."),
    ])
    async def test_early_exit_llm_refusal_falls_back(self, monkeypatch, flags, expected):
        from agents.core.chat_agent import ChatAgent
        from agents.state.chat_state import create_initial_state
        from core import chat_models

        monkeypatch.setattr(chat_models, "get_classifier_model", lambda: _FakeModel(_refusal("partial")))
        s = create_initial_state("q", "s")
        s.update(flags)
        out = await object.__new__(ChatAgent)._check_early_exit_node(s)
        assert out["final_response"] == expected
        assert out["early_exit_message"] == expected


def _failed_classification_patches(stack: ExitStack):
    async def intent(q, s=None):
        return "islamic"

    async def fiqh(q):
        return CLASSIFICATION_FAILED

    _NeverCalledPlanner.calls = 0
    stack.enter_context(patch("modules.classification.classifier.aclassify_intent", intent))
    stack.enter_context(patch("modules.fiqh.classifier.aclassify_fiqh_query", fiqh))
    stack.enter_context(patch("agents.core.chat_agent.ChatAnthropic", _NeverCalledPlanner))
    persisted = AsyncMock()
    stack.enter_context(patch("services.chat_persistence_service.aappend_turn_to_runtime_history", persisted))
    return persisted


class TestFailClosedPipelines:
    @pytest.mark.asyncio
    async def test_streaming(self):
        from core.pipeline_langgraph import chat_pipeline_streaming_agentic

        with ExitStack() as stack:
            persisted = _failed_classification_patches(stack)
            events = await _drain(await chat_pipeline_streaming_agentic(
                user_query="Is it permissible to ...?", session_id="fc-stream"))
        chunks = [d["token"] for e, d in events if e == "response_chunk"]
        assert chunks == [EARLY_EXIT_FIQH_UNAVAILABLE]
        types = [e for e, _ in events]
        assert types[-2:] == ["response_end", "done"]
        assert types.index("response_end") == types.index("response_chunk") + 1
        statuses = [d.get("message") for e, d in events if e == "status"]
        assert "Fiqh query detected..." not in statuses
        steps = [d.get("step") for e, d in events if e == "status"]
        assert not any(s and s.endswith("_tool") for s in steps)
        assert "error" not in types
        assert _NeverCalledPlanner.calls == 0
        assert persisted.await_args.kwargs["assistant_text"] == EARLY_EXIT_FIQH_UNAVAILABLE

    @pytest.mark.asyncio
    async def test_non_streaming(self):
        from core.pipeline_langgraph import chat_pipeline_agentic

        with ExitStack() as stack:
            _failed_classification_patches(stack)
            out = await chat_pipeline_agentic(user_query="Is it permissible to ...?", session_id="fc-nonstream")
        assert out["response"] == EARLY_EXIT_FIQH_UNAVAILABLE
        assert _NeverCalledPlanner.calls == 0

    @pytest.mark.asyncio
    async def test_genuine_out_of_scope_still_reaches_agent(self):
        from core.pipeline_langgraph import chat_pipeline_agentic

        planner = _ScriptedPlanner([AIMessage(content="no tools needed", response_metadata={"stop_reason": "end_turn"})])

        async def intent(q, s=None):
            return "islamic"

        async def fiqh(q):
            return "OUT_OF_SCOPE_FIQH"

        with patch("modules.classification.classifier.aclassify_intent", intent), \
                patch("modules.fiqh.classifier.aclassify_fiqh_query", fiqh), \
                patch("agents.core.chat_agent.ChatAnthropic", lambda *a, **k: planner):
            await chat_pipeline_agentic(user_query="Who was Imam Ali?", session_id="oos")
        assert len(planner.seen) == 1


# ---------------------------------------------------------------------------
# Generator refusal — streaming pipeline (mocked agent final state)
# ---------------------------------------------------------------------------

def _stream_chunks(*texts, stop_reason="end_turn"):
    out = [AIMessageChunk(content=[{"type": "thinking", "thinking": "t", "index": 0}])]
    out += [AIMessageChunk(content=t) for t in texts]
    out.append(AIMessageChunk(content="", response_metadata={"stop_reason": stop_reason}))
    return out


def _hadith_state():
    from agents.state.chat_state import create_initial_state

    s = create_initial_state("What about patience?", "gen-sess")
    s["retrieved_docs"] = [{"hadith_id": "h1", "page_content_en": "Patience is ...",
                            "metadata": {"sect": "shia", "book_title": "Al-Kafi"}}]
    s["runtime_session_id"] = "gen-sess"
    return s


def _fiqh_state():
    from agents.state.chat_state import create_initial_state

    s = create_initial_state("Does bleeding break wudu?", "fiqh-sess")
    s["fiqh_category"] = "VALID_SMALL"
    s["is_fiqh"] = True
    s["fiqh_filtered_docs"] = [{"chunk_id": "c1", "page_content": "Ruling 1.",
                                "metadata": {"source_book": "Islamic Laws", "chapter": "Wudu", "ruling_number": "12"}}]
    s["fiqh_sea_result"] = SEAResult(findings=[], verdict="SUFFICIENT", confirmed_facts=[], gaps=[])
    s["runtime_session_id"] = "fiqh-sess"
    return s


async def _run_stream_with_state(final_state, node_name, chunks):
    from core import chat_models
    from core.pipeline_langgraph import chat_pipeline_streaming_agentic

    mock_agent = MagicMock()

    async def fake_astream(*a, **k):
        yield {node_name: dict(final_state)}

    mock_agent.astream = fake_astream
    persisted = AsyncMock()
    with patch("core.pipeline_langgraph.ChatAgent", MagicMock(return_value=mock_agent)), \
            patch.object(chat_models, "get_generator_model", lambda: _FakeModel(chunks=chunks)), \
            patch("services.chat_persistence_service.aappend_turn_to_runtime_history", persisted), \
            patch("core.utils.aformat_references_as_json", AsyncMock(return_value=[])), \
            patch("core.utils.aformat_quran_references_as_json", AsyncMock(return_value=[])):
        events = await _drain(await chat_pipeline_streaming_agentic(
            user_query=final_state["user_query"], session_id=final_state["runtime_session_id"]))
    streamed = "".join(d["token"] for e, d in events if e == "response_chunk")
    stored = persisted.await_args.kwargs["assistant_text"] if persisted.await_args else None
    return events, streamed, stored


def _types(events):
    out = []
    for e, _ in events:
        if not out or out[-1] != e:
            out.append(e)
    return out


class TestStreamingGeneratorRefusal:
    @pytest.mark.asyncio
    async def test_hadith_refusal_no_text(self):
        events, streamed, stored = await _run_stream_with_state(_hadith_state(), "agent", _stream_chunks(stop_reason="refusal"))
        assert streamed == LLM_REFUSAL_MESSAGE
        assert stored == LLM_REFUSAL_MESSAGE

    @pytest.mark.asyncio
    async def test_hadith_empty(self):
        events, streamed, stored = await _run_stream_with_state(_hadith_state(), "agent", _stream_chunks())
        assert streamed == LLM_EMPTY_MESSAGE

    @pytest.mark.asyncio
    async def test_hadith_refusal_after_text(self):
        events, streamed, stored = await _run_stream_with_state(
            _hadith_state(), "agent", _stream_chunks("Patience ", "is a virtue.", stop_reason="refusal"))
        assert streamed == "Patience is a virtue." + INCOMPLETE_ANSWER_NOTICE
        assert stored == streamed.strip()

    @pytest.mark.asyncio
    async def test_hadith_event_sequence_unchanged_by_refusal(self):
        normal, _, _ = await _run_stream_with_state(_hadith_state(), "agent", _stream_chunks("A", "B"))
        refused, _, _ = await _run_stream_with_state(_hadith_state(), "agent", _stream_chunks(stop_reason="refusal"))
        partial, _, _ = await _run_stream_with_state(_hadith_state(), "agent", _stream_chunks("A", stop_reason="refusal"))
        assert _types(normal) == _types(refused) == _types(partial)
        assert "error" not in _types(normal)

    @pytest.mark.asyncio
    async def test_fiqh_refusal_no_text(self):
        from modules.fiqh.generator import FATWA_DISCLAIMER, GENERATION_FAILED_MESSAGE

        events, streamed, stored = await _run_stream_with_state(
            _fiqh_state(), "generate_fiqh_response", _stream_chunks(stop_reason="refusal"))
        assert streamed == GENERATION_FAILED_MESSAGE + FATWA_DISCLAIMER
        assert "## Sources" not in streamed
        assert stored == streamed

    @pytest.mark.asyncio
    async def test_fiqh_refusal_after_text(self):
        from modules.fiqh.generator import FATWA_DISCLAIMER, INSUFFICIENT_WARNING

        state = _fiqh_state()
        state["fiqh_sea_result"] = SEAResult(findings=[], verdict="INSUFFICIENT", confirmed_facts=[], gaps=["g"])
        events, streamed, stored = await _run_stream_with_state(
            state, "generate_fiqh_response", _stream_chunks("Wudu is broken [1].", stop_reason="refusal"))
        notice_at = streamed.index(INCOMPLETE_ANSWER_NOTICE)
        sources_at = streamed.index("## Sources")
        warning_at = streamed.index(INSUFFICIENT_WARNING)
        assert streamed.startswith("Wudu is broken [1].")
        assert notice_at < sources_at < warning_at
        assert streamed.endswith(FATWA_DISCLAIMER)
        # The refused partial ruling is never persisted (review fix): history
        # gets the same failure text as the non-streaming node.
        from modules.fiqh.generator import GENERATION_FAILED_MESSAGE

        assert stored == GENERATION_FAILED_MESSAGE + FATWA_DISCLAIMER
        assert "Wudu is broken" not in stored
        assert any(e == "fiqh_references" for e, _ in events)

    @pytest.mark.asyncio
    async def test_fiqh_event_sequence_on_refusal(self):
        normal, _, normal_stored = await _run_stream_with_state(
            _fiqh_state(), "generate_fiqh_response", _stream_chunks("Ans [1]."))
        partial, _, _ = await _run_stream_with_state(
            _fiqh_state(), "generate_fiqh_response", _stream_chunks("Ans [1].", stop_reason="refusal"))
        refused, _, _ = await _run_stream_with_state(
            _fiqh_state(), "generate_fiqh_response", _stream_chunks(stop_reason="refusal"))
        empty, _, _ = await _run_stream_with_state(
            _fiqh_state(), "generate_fiqh_response", _stream_chunks())
        # Non-failure turn: unchanged sequence, references included, and the
        # persisted text is the streamed answer.
        assert "fiqh_references" in _types(normal)
        assert _types(normal)[-1] == "done"
        assert normal_stored.startswith("Ans [1].")
        # Refused after text: same sequence as a normal turn.
        assert _types(partial) == _types(normal)
        # Answer replaced entirely by the failure message: no fiqh_references,
        # otherwise the same sequence.
        expected = [t for t in _types(normal) if t != "fiqh_references"]
        assert _types(refused) == expected
        assert _types(empty) == expected


# ---------------------------------------------------------------------------
# Generator refusal — non-streaming nodes
# ---------------------------------------------------------------------------

class TestNonStreamingNodes:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("response,expected", [
        (_refusal(), LLM_REFUSAL_MESSAGE),
        (_refusal("partial"), LLM_REFUSAL_MESSAGE),
        (_empty(), LLM_EMPTY_MESSAGE),
        (_listmsg(" Answer "), "Answer"),
    ])
    async def test_generate_response_node(self, monkeypatch, response, expected):
        from agents.core.chat_agent import ChatAgent
        from core import chat_models

        monkeypatch.setattr(chat_models, "get_generator_model", lambda: _FakeModel(response))
        state = _hadith_state()
        out = await object.__new__(ChatAgent)._generate_response_node(state)
        assert out["final_response"] == expected
        assert out["response_generated"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", [_refusal(), _refusal("Partial [1]"), _empty()])
    async def test_generate_fiqh_response_node_no_answer(self, monkeypatch, response):
        from agents.core.chat_agent import ChatAgent
        from core import chat_models
        from modules.fiqh.generator import FATWA_DISCLAIMER, GENERATION_FAILED_MESSAGE

        monkeypatch.setattr(chat_models, "get_generator_model", lambda: _FakeModel(response))
        out = await object.__new__(ChatAgent)._generate_fiqh_response_node(_fiqh_state())
        assert out["final_response"] == GENERATION_FAILED_MESSAGE + FATWA_DISCLAIMER
        assert "## Sources" not in out["final_response"]
        assert out["response_generated"] is True

    @pytest.mark.asyncio
    async def test_generate_fiqh_response_node_list_content(self, monkeypatch):
        from agents.core.chat_agent import ChatAgent
        from core import chat_models
        from modules.fiqh.generator import FATWA_DISCLAIMER

        monkeypatch.setattr(chat_models, "get_generator_model", lambda: _FakeModel(_listmsg("Yes [1].")))
        out = await object.__new__(ChatAgent)._generate_fiqh_response_node(_fiqh_state())
        assert out["final_response"].startswith("Yes [1].")
        assert "## Sources" in out["final_response"]
        assert out["final_response"].endswith(FATWA_DISCLAIMER)


# ---------------------------------------------------------------------------
# Planner refusal — both paths, with and without documents already retrieved
# ---------------------------------------------------------------------------

def _planner_patches(stack: ExitStack, planner, docs=True):
    async def intent(q, s=None):
        return "islamic"

    async def fiqh(q):
        return "OUT_OF_SCOPE_FIQH"

    async def shia(query, num_documents=5):
        return [{"hadith_id": "h1", "page_content_en": "text", "metadata": {"sect": "shia"}}] if docs else []

    stack.enter_context(patch("modules.classification.classifier.aclassify_intent", intent))
    stack.enter_context(patch("modules.fiqh.classifier.aclassify_fiqh_query", fiqh))
    stack.enter_context(patch("agents.core.chat_agent.ChatAnthropic", lambda *a, **k: planner))
    stack.enter_context(patch("modules.retrieval.retriever.aretrieve_shia_documents", shia))
    persisted = AsyncMock()
    stack.enter_context(patch("services.chat_persistence_service.aappend_turn_to_runtime_history", persisted))
    stack.enter_context(patch("core.utils.aformat_references_as_json", AsyncMock(return_value=[])))
    return persisted


class TestPlannerRefusal:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("after_retrieval", [False, True])
    async def test_non_streaming(self, after_retrieval):
        from core.pipeline_langgraph import chat_pipeline_agentic

        scripted = ([_tool_call_msg()] if after_retrieval else []) + [_refusal("partial")]
        planner = _ScriptedPlanner(scripted)
        with ExitStack() as stack:
            _planner_patches(stack, planner)
            out = await chat_pipeline_agentic(user_query="patience?", session_id=f"pr-{after_retrieval}")
        assert out["response"] == LLM_REFUSAL_MESSAGE
        assert any("refusal" in e.lower() for e in out["metadata"]["errors"])

    @pytest.mark.asyncio
    async def test_refused_message_not_in_state(self):
        from agents.state.chat_state import create_initial_state

        agent = _make_agent()
        refused = _refusal("partial")
        agent.llm = _ScriptedPlanner([refused])
        state = await agent._agent_node(create_initial_state("q", "s"))
        assert state["should_end"] is True
        assert state["final_response"] == state["early_exit_message"] == LLM_REFUSAL_MESSAGE
        assert not any(m is refused for m in state["messages"])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("after_retrieval", [False, True])
    async def test_streaming(self, after_retrieval):
        from core.pipeline_langgraph import chat_pipeline_streaming_agentic

        scripted = ([_tool_call_msg()] if after_retrieval else []) + [_refusal()]
        planner = _ScriptedPlanner(scripted)
        with ExitStack() as stack:
            persisted = _planner_patches(stack, planner)
            events = await _drain(await chat_pipeline_streaming_agentic(
                user_query="patience?", session_id=f"prs-{after_retrieval}"))
        chunks = [d["token"] for e, d in events if e == "response_chunk"]
        assert chunks == [LLM_REFUSAL_MESSAGE]
        assert [e for e, _ in events][-2:] == ["response_end", "done"]
        assert persisted.await_args.kwargs["assistant_text"] == LLM_REFUSAL_MESSAGE


# ---------------------------------------------------------------------------
# Review fixes: classifier refusal takes the UNETHICAL decline route
# ---------------------------------------------------------------------------

UNETHICAL_FALLBACK = "I'm unable to answer this question as it involves something harmful or unethical."


def _classifier_refusal_patches(stack: ExitStack, decline_response):
    """The fiqh classifier call is refused; the UNETHICAL decline call (also
    get_classifier_model) returns `decline_response`."""
    from core import chat_models

    calls = {"n": 0}
    classifier_refusal = _refusal('{"category": "VALID_SMALL"}')

    class _Model(_FakeModel):
        async def ainvoke(self, messages, *a, **k):
            calls["n"] += 1
            return classifier_refusal if calls["n"] == 1 else decline_response

    async def intent(q, s=None):
        return "islamic"

    _NeverCalledPlanner.calls = 0
    stack.enter_context(patch("modules.classification.classifier.aclassify_intent", intent))
    stack.enter_context(patch.object(chat_models, "get_classifier_model", lambda: _Model()))
    stack.enter_context(patch("agents.core.chat_agent.ChatAnthropic", _NeverCalledPlanner))
    persisted = AsyncMock()
    stack.enter_context(patch("services.chat_persistence_service.aappend_turn_to_runtime_history", persisted))
    return persisted, calls


class TestClassifierRefusalRoute:
    @pytest.mark.asyncio
    async def test_node_routes_refusal_as_unethical(self):
        from agents.core.chat_agent import ChatAgent
        from agents.state.chat_state import create_initial_state

        with ExitStack() as stack:
            _classifier_refusal_patches(stack, _refusal())
            agent = object.__new__(ChatAgent)
            result = await agent._fiqh_classification_node(create_initial_state("q", "s"))
        assert result["fiqh_category"] == "UNETHICAL"
        assert result["is_fiqh"] is False
        state = create_initial_state("q", "s")
        state.update(result)
        assert _router()(state) == "exit"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("decline,expected", [
        (_refusal(), UNETHICAL_FALLBACK),                 # decline call refused too -> constant
        (_listmsg("I can't help with that."), "I can't help with that."),
    ])
    async def test_streaming(self, decline, expected):
        from core.pipeline_langgraph import chat_pipeline_streaming_agentic

        with ExitStack() as stack:
            persisted, calls = _classifier_refusal_patches(stack, decline)
            events = await _drain(await chat_pipeline_streaming_agentic(
                user_query="refused question", session_id="cr-stream"))
        assert [d["token"] for e, d in events if e == "response_chunk"] == [expected]
        assert [e for e, _ in events][-2:] == ["response_end", "done"]
        assert EARLY_EXIT_FIQH_UNAVAILABLE not in json.dumps([d for _, d in events])
        assert _NeverCalledPlanner.calls == 0
        assert calls["n"] == 2  # classifier + the existing decline call, nothing else
        assert persisted.await_args.kwargs["assistant_text"] == expected

    @pytest.mark.asyncio
    async def test_non_streaming(self):
        from core.pipeline_langgraph import chat_pipeline_agentic

        with ExitStack() as stack:
            _classifier_refusal_patches(stack, _refusal())
            out = await chat_pipeline_agentic(user_query="refused question", session_id="cr-nonstream")
        assert out["response"] == UNETHICAL_FALLBACK
        assert _NeverCalledPlanner.calls == 0


@pytest.mark.parametrize("raw,model,has_thinking", [
    ("  claude-sonnet-5-5 ", "claude-sonnet-5-5", True),
    ("claude-sonnet-4-6\n", "claude-sonnet-4-6", False),
])
def test_agent_model_id_stripped_once(raw, model, has_thinking):
    payload = _agent_payload(_make_agent(raw), [HumanMessage(content="hi")])
    assert payload["model"] == model
    assert ("thinking" in payload) is has_thinking
    assert ("temperature" in payload) is (not has_thinking)
