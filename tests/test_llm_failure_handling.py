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
