"""
DEE-61: per-request `effort_level` (high | quick) on the agentic endpoints.

Covers:
- Normalisation (core.effort_level) and ChatRequest validation (422 path).
- api/chat.py `_build_agent_config`: nested effort_level dropped, parse
  fallback kept, top-level field wins; plus a route-level 422 / plumbing check.
- Quick planner behaviour through the real compiled graph (fake LLM, stub
  tools): 1 planner call for an English query, 2 for translate-first, and
  more under `high` with the same fake.
- Quick retrieval defaults / clamps and the planner hint (dynamic message
  only; byte-identical initial message under `high`).
- anthropic_request_kwargs / get_generator_model / QUICK_SONNET_5_5_EFFORT.
- generator_messages(concise=...) in both cache shapes.
- Streaming pipeline: quick requests concise messages + quick model; high
  makes exactly today's calls.
- Fiqh invariance: identical fiqh generation, SSE and subgraph input for
  high vs quick.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import types
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.tools import tool
from pydantic import ValidationError

import agents.core.chat_agent as chat_agent_mod
from agents.config.agent_config import AgentConfig, RetrievalConfig
from agents.core.chat_agent import (
    QUICK_PLANNER_HINT,
    ChatAgent,
)
from agents.state.chat_state import create_initial_state
from core import pipeline_langgraph, prompt_templates
from core.effort_level import (
    DEFAULT_EFFORT_LEVEL,
    effective_effort_level,
    normalize_effort_level,
)
from models.schemas import ChatRequest


# ---------------------------------------------------------------------------
# Normalisation + request model
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, "high"),
        ("high", "high"),
        ("quick", "quick"),
        ("QUICK", "quick"),
        ("  Quick  ", "quick"),
        ("High effort", "high"),
        ("high-effort", "high"),
        ("HIGH_EFFORT", "high"),
        ("quick response", "quick"),
        ("Quick Response", "quick"),
        ("quick_response", "quick"),
        ("quick-response", "quick"),
        ("quick  \t response", "quick"),
    ],
)
def test_normalize_effort_level_accepts_aliases(value, expected):
    assert normalize_effort_level(value) == expected


@pytest.mark.parametrize("value", ["", "   ", "medium", "low", "fast", "quickest", True, False, 1, 0, 2.5, ["quick"], {"x": 1}])
def test_normalize_effort_level_rejects_invalid(value):
    with pytest.raises(ValueError) as exc:
        normalize_effort_level(value)
    assert "high" in str(exc.value) and "quick" in str(exc.value)


def _req(**extra) -> ChatRequest:
    return ChatRequest(user_query="q", session_id="s", language="english", **extra)


def test_chat_request_defaults_to_high_when_omitted_or_null():
    assert _req().effort_level == "high"
    assert _req(effort_level=None).effort_level == "high"
    assert DEFAULT_EFFORT_LEVEL == "high"


@pytest.mark.parametrize("value,expected", [("quick", "quick"), ("Quick response", "quick"), ("High effort", "high")])
def test_chat_request_normalises(value, expected):
    assert _req(effort_level=value).effort_level == expected


@pytest.mark.parametrize("value", ["medium", "", "  ", True, 1])
def test_chat_request_rejects_invalid(value):
    with pytest.raises(ValidationError):
        _req(effort_level=value)


def test_effective_effort_level_fiqh_is_always_high():
    assert effective_effort_level({"is_fiqh": True}, "quick") == "high"
    assert effective_effort_level({"fiqh_category": "VALID_SMALL"}, "quick") == "high"
    assert effective_effort_level({"fiqh_category": "OUT_OF_SCOPE_FIQH", "is_fiqh": False}, "quick") == "quick"
    assert effective_effort_level({}, "quick") == "quick"
    assert effective_effort_level(None, None) == "high"


def test_agent_config_effort_level_default_and_validation():
    assert AgentConfig().effort_level == "high"
    assert AgentConfig(effort_level="quick").effort_level == "quick"
    with pytest.raises(ValidationError):
        AgentConfig(effort_level="medium")


# ---------------------------------------------------------------------------
# api/chat.py (imported with core.auth stubbed: the real module fetches JWKS
# over the network at import time)
# ---------------------------------------------------------------------------


@pytest.fixture
def chat_api(monkeypatch):
    fake_auth = types.ModuleType("core.auth")

    async def _auth():
        return None

    fake_auth.auth = _auth
    monkeypatch.setitem(sys.modules, "core.auth", fake_auth)
    monkeypatch.delitem(sys.modules, "api.chat", raising=False)
    module = importlib.import_module("api.chat")
    yield module
    sys.modules.pop("api.chat", None)


def _build(chat_api, config_dict, level):
    return chat_api._build_agent_config(
        config_dict, level, corr_id="c", session_id="s", endpoint="/chat/agentic"
    )


def test_build_agent_config_high_without_config_is_none(chat_api):
    # Default path unchanged: the pipeline falls back to DEFAULT_AGENT_CONFIG.
    assert _build(chat_api, None, "high") is None


def test_build_agent_config_quick_without_config(chat_api):
    cfg = _build(chat_api, None, "quick")
    assert cfg.effort_level == "quick"
    assert cfg.retrieval == AgentConfig().retrieval


def test_nested_effort_level_is_ignored_and_cannot_discard_config(chat_api):
    config_dict = {"retrieval": {"shia_doc_count": 7}, "max_iterations": 4, "effort_level": "garbage"}
    cfg = _build(chat_api, config_dict, "high")
    assert cfg.effort_level == "high"
    assert cfg.retrieval.shia_doc_count == 7
    assert cfg.max_iterations == 4
    assert "effort_level" in config_dict  # caller's dict not mutated

    cfg = _build(chat_api, {"retrieval": {"shia_doc_count": 7}, "effort_level": "quick"}, "high")
    assert cfg.effort_level == "high", "only the top-level field may set the level"

    cfg = _build(chat_api, {"retrieval": {"shia_doc_count": 7}, "effort_level": "high"}, "quick")
    assert cfg.effort_level == "quick"
    assert cfg.retrieval.shia_doc_count == 7


def test_bad_config_still_falls_back_to_default_with_level(chat_api):
    assert _build(chat_api, {"retrieval": {"shia_doc_count": "lots"}}, "high") is None
    cfg = _build(chat_api, {"retrieval": {"shia_doc_count": "lots"}}, "quick")
    assert cfg.effort_level == "quick"
    assert cfg.retrieval == AgentConfig().retrieval


def _route_client(chat_api, monkeypatch, captured):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from core.rate_limit import enforce_chat_rate_limit

    async def _fake_pipeline(**kwargs):
        captured.append(kwargs)
        return {"response": "ok"}

    monkeypatch.setattr(chat_api.pipeline_langgraph, "chat_pipeline_agentic", _fake_pipeline)
    app = FastAPI()
    app.include_router(chat_api.chat_router)

    async def _noop():
        return None

    app.dependency_overrides[chat_api.auth] = _noop
    app.dependency_overrides[enforce_chat_rate_limit] = _noop
    return TestClient(app)


def test_route_rejects_invalid_effort_level_with_422(chat_api, monkeypatch):
    captured: list = []
    client = _route_client(chat_api, monkeypatch, captured)
    body = {"user_query": "q", "session_id": "s", "language": "english", "effort_level": "turbo"}
    resp = client.post("/chat/agentic", json=body)
    assert resp.status_code == 422
    assert captured == []


def test_route_passes_quick_to_pipeline(chat_api, monkeypatch):
    captured: list = []
    client = _route_client(chat_api, monkeypatch, captured)
    body = {"user_query": "q", "session_id": "s", "language": "english", "effort_level": "Quick response"}
    resp = client.post("/chat/agentic", json=body)
    assert resp.status_code == 200
    assert captured[0]["config"].effort_level == "quick"

    captured.clear()
    body.pop("effort_level")
    assert client.post("/chat/agentic", json=body).status_code == 200
    assert captured[0]["config"] is None  # default path unchanged


# ---------------------------------------------------------------------------
# Quick planner through the real compiled graph
# ---------------------------------------------------------------------------


def _doc(i: int) -> Dict[str, Any]:
    return {
        "hadith_id": f"h-{i}",
        "metadata": {"hadith_id": f"h-{i}", "sect": "shia", "book_title": "Al-Kafi"},
        "page_content_en": f"Hadith text {i}",
    }


def _stub_tools(tool_log: List[tuple]):
    @tool
    async def translate_to_english_tool(text: str, source_language: str = "") -> Dict[str, str]:
        """Translate."""
        tool_log.append(("translate", text))
        return {"translated_text": "What is patience?", "original_text": text, "source_language": "urdu"}

    @tool
    async def enhance_query_tool(query: str, session_id: str = "") -> Dict[str, str]:
        """Enhance."""
        tool_log.append(("enhance", query))
        return {"enhanced_query": query + " enhanced"}

    @tool
    async def retrieve_shia_documents_tool(query: str, num_documents: int = 5) -> Dict[str, Any]:
        """Shia."""
        tool_log.append(("shia", num_documents))
        n = len([t for t in tool_log if t[0] == "shia"])
        docs = [_doc(n * 100 + i) for i in range(num_documents)]
        return {"source": "shia", "documents": docs, "count": len(docs), "query_used": query}

    @tool
    async def retrieve_sunni_documents_tool(query: str, num_documents: int = 2) -> Dict[str, Any]:
        """Sunni."""
        tool_log.append(("sunni", num_documents))
        return {"source": "sunni", "documents": [], "count": 0, "query_used": query}

    @tool
    async def retrieve_quran_tafsir_tool(query: str, num_documents: int = 3) -> Dict[str, Any]:
        """Quran."""
        tool_log.append(("quran", num_documents))
        return {"source": "quran_tafsir", "documents": [], "count": 0, "query_used": query}

    return [
        translate_to_english_tool,
        enhance_query_tool,
        retrieve_shia_documents_tool,
        retrieve_sunni_documents_tool,
        retrieve_quran_tafsir_tool,
    ]


def _install_graph_stubs(monkeypatch, script):
    """script(call_index) -> AIMessage. Returns the list of planner calls."""
    planner_calls: List[list] = []

    async def _fake_retry_ainvoke(llm, messages):
        planner_calls.append(list(messages))
        return script(len(planner_calls))

    monkeypatch.setattr(chat_agent_mod, "_retry_ainvoke", _fake_retry_ainvoke)
    monkeypatch.setattr(ChatAgent, "_create_llm_with_tools", lambda self: object())

    async def _no_history(session_id):
        return []

    monkeypatch.setattr(ChatAgent, "_aload_runtime_messages", staticmethod(_no_history))

    import modules.classification.classifier as intent_mod
    import modules.fiqh.classifier as fiqh_mod

    async def _intent(query, session_id=None):
        return "islamic"

    async def _fiqh(query):
        return "OUT_OF_SCOPE_FIQH"

    monkeypatch.setattr(intent_mod, "aclassify_intent", _intent)
    monkeypatch.setattr(fiqh_mod, "aclassify_fiqh_query", _fiqh)
    return planner_calls


def _always_retrieve(i: int) -> AIMessage:
    # A greedy planner: keeps asking for more retrieval forever.
    return AIMessage(
        content="",
        tool_calls=[{"name": "retrieve_shia_documents_tool", "args": {"query": f"q{i}"}, "id": f"call-{i}"}],
    )


def _translate_then_retrieve(i: int) -> AIMessage:
    if i == 1:
        return AIMessage(
            content="",
            tool_calls=[{"name": "translate_to_english_tool", "args": {"text": "sabr kya hai"}, "id": "t-1"}],
        )
    return _always_retrieve(i)


async def _run_graph(level: str, monkeypatch, script, *, streaming: bool = True, query: str = "What is patience?"):
    tool_log: List[tuple] = []
    planner_calls = _install_graph_stubs(monkeypatch, script)
    agent = ChatAgent(AgentConfig(effort_level=level))
    agent.tools = _stub_tools(tool_log)
    final: Dict[str, Any] = {}
    async for event in agent.astream(
        user_query=query,
        session_id=f"dee61-{level}",
        config=agent.config.to_dict(),
        streaming_mode=streaming,
    ):
        for _node, delta in event.items():
            if isinstance(delta, dict):
                final.update(delta)
    return planner_calls, tool_log, final


def test_quick_english_query_makes_one_planner_call(monkeypatch):
    planner_calls, tool_log, final = asyncio.run(_run_graph("quick", monkeypatch, _always_retrieve))
    assert len(planner_calls) == 1
    assert tool_log == [("shia", 3)]  # quick default cap
    assert len(final["retrieved_docs"]) == 3
    assert not any("Max iterations" in e for e in final.get("errors", []))
    # No dangling human message; last message is the ToolMessage.
    last = final["messages"][-1]
    assert getattr(last, "type", None) == "tool"
    assert not getattr(last, "tool_calls", None)


def test_quick_translate_first_makes_two_planner_calls(monkeypatch):
    planner_calls, tool_log, final = asyncio.run(
        _run_graph("quick", monkeypatch, _translate_then_retrieve, query="sabr kya hai")
    )
    assert len(planner_calls) == 2
    assert [t[0] for t in tool_log] == ["translate", "shia"]
    assert final["retrieved_docs"]
    assert not any("Max iterations" in e for e in final.get("errors", []))


def test_high_same_fake_makes_more_planner_calls(monkeypatch):
    planner_calls, tool_log, final = asyncio.run(_run_graph("high", monkeypatch, _always_retrieve))
    assert len(planner_calls) == 3  # default max_iterations
    assert tool_log == [("shia", 5)] * 3
    assert any("Max iterations (3) reached" in e for e in final["errors"])


def test_quick_non_streaming_generates_concise(monkeypatch):
    calls: Dict[str, Any] = {}
    real_generator_messages = prompt_templates.generator_messages

    def _gm(*args, **kwargs):
        calls["messages_kwargs"] = kwargs
        return real_generator_messages(*args, **kwargs)

    def _model(*args, **kwargs):
        calls["model_kwargs"] = kwargs
        return "MODEL"

    monkeypatch.setattr(prompt_templates, "generator_messages", _gm)
    import core.chat_models as chat_models

    monkeypatch.setattr(chat_models, "get_generator_model", _model)

    # The fake planner also serves the generator call (_retry_ainvoke).
    def _script(i):
        if i == 1:
            return _always_retrieve(i)
        return AIMessage(content="Short answer.")

    planner_calls, _tool_log, final = asyncio.run(
        _run_graph("quick", monkeypatch, _script, streaming=False)
    )
    assert final["final_response"] == "Short answer."
    assert calls["messages_kwargs"].get("concise") is True
    assert calls["model_kwargs"] == {"quick": True}
    assert len(planner_calls) == 2  # 1 planner + 1 generation


# ---------------------------------------------------------------------------
# Retrieval defaults / clamps + planner hint
# ---------------------------------------------------------------------------


def _agent(monkeypatch, **config_kwargs) -> ChatAgent:
    monkeypatch.setattr(ChatAgent, "_create_llm_with_tools", lambda self: object())
    return ChatAgent(AgentConfig(**config_kwargs))


def _state(agent, **kwargs):
    return create_initial_state(
        user_query="Tell me about patience",
        session_id="runtime-session",
        config=agent.config.to_dict(),
        **kwargs,
    )


def _retrieval_calls(**args):
    return [
        {"name": "retrieve_shia_documents_tool", "args": dict(args)},
        {"name": "retrieve_sunni_documents_tool", "args": dict(args)},
        {"name": "retrieve_quran_tafsir_tool", "args": dict(args)},
    ]


def test_quick_defaults_and_clamps(monkeypatch):
    agent = _agent(monkeypatch, effort_level="quick")
    state = _state(agent)
    calls = _retrieval_calls()
    agent._apply_tool_call_defaults(state, calls)
    assert [c["args"]["num_documents"] for c in calls] == [3, 1, 2]

    calls = _retrieval_calls(num_documents=50)
    agent._apply_tool_call_defaults(state, calls)
    assert [c["args"]["num_documents"] for c in calls] == [3, 1, 2]

    calls = _retrieval_calls(num_documents=0)
    agent._apply_tool_call_defaults(state, calls)
    assert [c["args"]["num_documents"] for c in calls] == [1, 0, 0]

    # Configured counts below the caps are kept (min(configured, cap)).
    agent = _agent(
        monkeypatch,
        effort_level="quick",
        retrieval=RetrievalConfig(shia_doc_count=2, sunni_doc_count=0, quran_doc_count=1),
    )
    calls = _retrieval_calls()
    agent._apply_tool_call_defaults(_state(agent), calls)
    assert [c["args"]["num_documents"] for c in calls] == [2, 0, 1]


def test_high_defaults_and_clamps_unchanged(monkeypatch):
    agent = _agent(monkeypatch)
    state = _state(agent)
    calls = _retrieval_calls()
    agent._apply_tool_call_defaults(state, calls)
    assert [c["args"]["num_documents"] for c in calls] == [5, 2, 3]

    calls = _retrieval_calls(num_documents=50)
    agent._apply_tool_call_defaults(state, calls)
    assert [c["args"]["num_documents"] for c in calls] == [10, 5, 5]

    agent = _agent(monkeypatch, retrieval=RetrievalConfig(shia_doc_count=8, sunni_doc_count=4, quran_doc_count=5))
    calls = _retrieval_calls()
    agent._apply_tool_call_defaults(_state(agent), calls)
    assert [c["args"]["num_documents"] for c in calls] == [8, 4, 5]


def test_initial_message_high_is_byte_identical_to_legacy(monkeypatch):
    agent = _agent(monkeypatch)
    for language in ("english", "urdu"):
        state = _state(agent, target_language=language)
        expected_parts = [
            f"User query: {state['user_query']}",
            f"Working query: {state['working_query']}",
            f"Runtime session key: {state['runtime_session_id']}",
            "Default retrieval counts: Shia=5, Sunni=2, Quran/Tafsir=3",
        ]
        if language != "english":
            expected_parts.append(f"User's preferred language: {language}")
        message = agent._build_initial_user_message(state)
        assert message == "\n".join(expected_parts)
        assert QUICK_PLANNER_HINT not in message


def test_initial_message_quick_has_counts_and_hint(monkeypatch):
    agent = _agent(monkeypatch, effort_level="quick")
    message = agent._build_initial_user_message(_state(agent))
    assert "Default retrieval counts: Shia=3, Sunni=1, Quran/Tafsir=2" in message
    assert message.endswith(QUICK_PLANNER_HINT)


def test_quick_hint_never_in_system_prompt(monkeypatch):
    from agents.prompts.agent_prompts import AGENT_SYSTEM_PROMPT

    planner_calls, _log, _final = asyncio.run(_run_graph("quick", monkeypatch, _always_retrieve))
    system = planner_calls[0][0]
    assert isinstance(system, SystemMessage)
    assert system.content[0]["text"] == AGENT_SYSTEM_PROMPT
    assert QUICK_PLANNER_HINT not in AGENT_SYSTEM_PROMPT
    human = planner_calls[0][-1]
    assert isinstance(human, HumanMessage)
    assert QUICK_PLANNER_HINT in human.content[0]["text"]


# ---------------------------------------------------------------------------
# Model settings
# ---------------------------------------------------------------------------


MODELS = ["claude-sonnet-5-5", "claude-haiku-5-5", "claude-sonnet-4-6", "claude-haiku-4-5-20251001", "other-model", ""]


@pytest.mark.parametrize("model", MODELS)
def test_request_kwargs_default_unchanged(model):
    from core.chat_models import anthropic_request_kwargs

    for temp in (None, 0.7):
        base = anthropic_request_kwargs(model, temperature=temp)
        assert anthropic_request_kwargs(model, temperature=temp, effort_level=None) == base
        assert anthropic_request_kwargs(model, temperature=temp, effort_level="high") == base


def test_request_kwargs_quick():
    from core.chat_models import anthropic_request_kwargs

    quick = anthropic_request_kwargs("claude-sonnet-5-5", effort_level="quick")
    assert quick == {
        "thinking": {"type": "between_tools"},
        "model_kwargs": {"output_config": {"effort": "medium"}},
    }
    for model in MODELS[1:]:
        assert anthropic_request_kwargs(model, temperature=0.7, effort_level="quick") == anthropic_request_kwargs(
            model, temperature=0.7
        )


@pytest.mark.parametrize("value,ok", [("medium", True), ("high", True), ("HIGH", True), ("low", False), ("max", False), ("garbage", False)])
def test_quick_sonnet_effort_setting_validation(monkeypatch, value, ok):
    import core.config as config

    monkeypatch.setenv("QUICK_SONNET_5_5_EFFORT", value)
    if ok:
        assert config._effort_setting("QUICK_SONNET_5_5_EFFORT", "medium", allowed=("medium", "high")) == value.lower()
    else:
        with pytest.raises(ValueError):
            config._effort_setting("QUICK_SONNET_5_5_EFFORT", "medium", allowed=("medium", "high"))
    assert config.QUICK_SONNET_5_5_EFFORT == "medium"  # default in the test env


def test_get_generator_model_quick(monkeypatch):
    import core.chat_models as chat_models
    import core.config as config

    monkeypatch.setattr(config, "LARGE_LLM", "claude-sonnet-5-5")
    default = chat_models.get_generator_model()
    quick = chat_models.get_generator_model(quick=True)
    assert default.max_tokens == 8000
    assert default.model_kwargs["output_config"]["effort"] == config.SONNET_5_5_EFFORT
    assert quick.max_tokens == 2000
    assert quick.model_kwargs["output_config"]["effort"] == "medium"
    assert quick.default_request_timeout == default.default_request_timeout


def test_planner_llm_effort(monkeypatch):
    captured = []

    class _FakeChat:
        def __init__(self, **kwargs):
            captured.append(kwargs)

        def bind_tools(self, tools):
            return self

    monkeypatch.setattr(chat_agent_mod, "ChatAnthropic", _FakeChat)
    from agents.config.agent_config import ModelConfig

    model = ModelConfig(agent_model="claude-sonnet-5-5")
    ChatAgent(AgentConfig(model=model))
    ChatAgent(AgentConfig(model=model, effort_level="quick"))
    assert captured[0]["model_kwargs"]["output_config"]["effort"] == "high"
    assert captured[1]["model_kwargs"]["output_config"]["effort"] == "medium"
    for key in ("model", "max_tokens", "thinking", "timeout", "max_retries"):
        assert captured[0][key] == captured[1][key]


# ---------------------------------------------------------------------------
# generator_messages(concise=...)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cache_v2", ["1", "0"])
def test_generator_messages_concise(monkeypatch, cache_v2):
    monkeypatch.setenv("AGENT_CACHE_V2", cache_v2)
    history = [HumanMessage(content="Who was Imam Ali?"), AIMessage(content="He was...")]
    kwargs = dict(query="What is sabr?", references="REFS", target_language="urdu", chat_history=history)

    base = prompt_templates.generator_messages(**kwargs)
    off = prompt_templates.generator_messages(**kwargs, concise=False)
    on = prompt_templates.generator_messages(**kwargs, concise=True)

    assert off == base
    assert len(on) == len(base)
    assert on[:-1] == base[:-1], "system block and history must be byte-identical"
    assert on[-1] != base[-1]
    final = on[-1].content
    assert prompt_templates.QUICK_ANSWER_DIRECTIVE in final
    assert final.endswith("User Query: What is sabr?")
    assert final.index(prompt_templates.QUICK_ANSWER_DIRECTIVE) < final.index("User Query:")
    # Only the directive was added.
    assert final.replace(prompt_templates.QUICK_ANSWER_DIRECTIVE + "\n\n", "") == base[-1].content


def test_generator_static_block_unchanged():
    from core.prompt_templates import _GENERATOR_STATIC, QUICK_ANSWER_DIRECTIVE

    assert QUICK_ANSWER_DIRECTIVE not in _GENERATOR_STATIC
    assert QUICK_ANSWER_DIRECTIVE not in prompt_templates.generatorSystemTemplate


# ---------------------------------------------------------------------------
# Streaming pipeline (non-fiqh)
# ---------------------------------------------------------------------------


def _fake_agent_class(node_name: str, state: dict):
    class FakeAgent:
        def __init__(self, config):
            self.config = config

        async def astream(self, **kwargs):
            yield {node_name: dict(state)}

    return FakeAgent


class _FakeStreamModel:
    def __init__(self, texts, sink):
        self._texts = texts
        self._sink = sink

    async def astream(self, messages):
        self._sink.append(messages)
        for t in self._texts:
            yield SimpleNamespace(content=t, response_metadata={})


def _drive(monkeypatch, agent_cls, config, *, records):
    import core.chat_models as chat_models
    from services import chat_persistence_service

    real_generator_messages = prompt_templates.generator_messages

    def _gm(*args, **kwargs):
        records["gm_calls"].append((args, kwargs))
        return real_generator_messages(*args, **kwargs)

    def _model(*args, **kwargs):
        records["model_calls"].append((args, kwargs))
        return _FakeStreamModel(["Answer ", "text."], records["streamed_messages"])

    async def _persist(**kwargs):
        records["persisted"].append(kwargs)

    monkeypatch.setattr(prompt_templates, "generator_messages", _gm)
    monkeypatch.setattr(chat_models, "get_generator_model", _model)
    monkeypatch.setattr(chat_persistence_service, "aappend_turn_to_runtime_history", _persist)
    monkeypatch.setattr(pipeline_langgraph, "ChatAgent", agent_cls)

    async def _run():
        response = await pipeline_langgraph.chat_pipeline_streaming_agentic(
            user_query="What is patience?",
            session_id="dee61-stream",
            target_language="english",
            config=config,
        )
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
        return "".join(chunks)

    return asyncio.run(_run())


def _records():
    return {"gm_calls": [], "model_calls": [], "streamed_messages": [], "persisted": []}


def _hadith_state():
    s = create_initial_state("What is patience?", "dee61-stream")
    s["retrieved_docs"] = [_doc(1)]
    s["runtime_session_id"] = "dee61-stream"
    return s


def test_streaming_quick_requests_concise_and_quick_model(monkeypatch):
    records = _records()
    sse = _drive(monkeypatch, _fake_agent_class("agent", _hadith_state()), AgentConfig(effort_level="quick"), records=records)
    assert records["model_calls"] == [((), {"quick": True})]
    assert records["gm_calls"][0][1]["concise"] is True
    assert prompt_templates.QUICK_ANSWER_DIRECTIVE in records["streamed_messages"][0][-1].content
    assert "event: done" in sse


@pytest.mark.parametrize("config", [None, AgentConfig(), AgentConfig(effort_level="high")])
def test_streaming_high_makes_todays_calls(monkeypatch, config):
    records = _records()
    _drive(monkeypatch, _fake_agent_class("agent", _hadith_state()), config, records=records)
    assert records["model_calls"] == [((), {})]
    args, kwargs = records["gm_calls"][0]
    assert args == ()
    assert set(kwargs) == {"query", "references", "target_language", "chat_history"}
    assert prompt_templates.QUICK_ANSWER_DIRECTIVE not in records["streamed_messages"][0][-1].content


def test_breadcrumb_effort_level_only_when_not_default(monkeypatch):
    captured = []
    monkeypatch.setattr(pipeline_langgraph, "record_cache_metrics_breadcrumb", lambda **kw: captured.append(kw))
    pipeline_langgraph._emit_cache_metrics_breadcrumb({"iterations": 1})
    pipeline_langgraph._emit_cache_metrics_breadcrumb({"iterations": 1}, "high")
    pipeline_langgraph._emit_cache_metrics_breadcrumb({"iterations": 1}, "quick")
    assert "effort_level" not in captured[0]
    assert "effort_level" not in captured[1]
    assert captured[2]["effort_level"] == "quick"


def test_breadcrumb_reports_effective_level_for_fiqh(monkeypatch):
    # A fiqh turn always runs at high, so a requested "quick" is not reported.
    captured = []
    monkeypatch.setattr(pipeline_langgraph, "record_cache_metrics_breadcrumb", lambda **kw: captured.append(kw))
    pipeline_langgraph._emit_cache_metrics_breadcrumb(
        {"iterations": 1, "is_fiqh": True, "fiqh_category": "VALID_SMALL"}, "quick"
    )
    assert "effort_level" not in captured[0]


def test_fiqh_category_sets_stay_in_sync():
    # core.effort_level keeps its own copy (importing the agent would be
    # circular); a category added to routing must be added there too, or the
    # fiqh exemption would silently stop covering it.
    import core.effort_level as effort_level_mod

    assert (
        set(effort_level_mod._FIQH_CATEGORIES)
        == set(pipeline_langgraph.VALID_FIQH_CATEGORIES)
        == set(chat_agent_mod._VALID_FIQH_CATEGORIES)
    )


# ---------------------------------------------------------------------------
# Fiqh invariance
# ---------------------------------------------------------------------------


def _fiqh_doc(n: str = "712") -> dict:
    return {
        "chunk_id": f"ruling_{n}_chunk0",
        "metadata": {
            "source_book": "Islamic Laws",
            "chapter": "Chapter of Purity",
            "section": "Wudu",
            "ruling_number": n,
            "text_en": f"Ruling {n} text",
        },
        "page_content": f"Ruling {n} text",
    }


def _fiqh_state():
    s = create_initial_state("Is wudu needed?", "dee61-stream")
    s["fiqh_category"] = "VALID_SMALL"
    s["is_fiqh"] = True
    s["fiqh_filtered_docs"] = [_fiqh_doc()]
    s["fiqh_sea_result"] = None
    s["runtime_session_id"] = "dee61-stream"
    return s


def test_fiqh_streaming_identical_for_high_and_quick(monkeypatch):
    outputs = {}
    for level in ("high", "quick"):
        records = _records()
        sse = _drive(
            monkeypatch,
            _fake_agent_class("generate_fiqh_response", _fiqh_state()),
            AgentConfig(effort_level=level),
            records=records,
        )
        outputs[level] = (sse, records)

    sse_high, rec_high = outputs["high"]
    sse_quick, rec_quick = outputs["quick"]
    assert sse_high == sse_quick
    assert "fiqh_references" in sse_high
    assert rec_high["model_calls"] == rec_quick["model_calls"] == [((), {})]
    assert rec_high["streamed_messages"] == rec_quick["streamed_messages"]
    assert rec_high["gm_calls"] == rec_quick["gm_calls"] == []  # fiqh uses its own prompt
    assert rec_high["persisted"] == rec_quick["persisted"]


def test_fiqh_subgraph_input_identical_for_high_and_quick(monkeypatch):
    import agents.fiqh.fiqh_graph as fiqh_graph_mod

    inputs = []

    class _FakeSubgraph:
        async def ainvoke(self, payload):
            inputs.append(payload)
            return {"accumulated_docs": [], "sea_result": None, "status_events": []}

    monkeypatch.setattr(fiqh_graph_mod, "fiqh_subgraph", _FakeSubgraph())
    results = []
    for level in ("high", "quick"):
        agent = _agent(monkeypatch, effort_level=level)
        state = _fiqh_state()
        state["config"] = agent.config.to_dict()
        results.append(asyncio.run(agent._call_fiqh_subgraph_node(state)))

    assert inputs[0] == inputs[1]
    assert results[0] == results[1]


# ---------------------------------------------------------------------------
# Quick mode + fallback retrieval (planner ends without retrieving)
# ---------------------------------------------------------------------------


def _stub_fallback_modules(monkeypatch) -> Dict[str, list]:
    """The fallback node calls the real enhance / Shia retrieval tools, which
    delegate to these module functions."""
    calls: Dict[str, list] = {"enhance": [], "retrieve": []}

    async def _enhance(query, session_id=None):
        calls["enhance"].append(query)
        return query + " (resolved)"

    async def _retrieve_shia(query, no_of_docs):
        calls["retrieve"].append((query, no_of_docs))
        return [_doc(i) for i in range(no_of_docs)]

    monkeypatch.setattr("modules.enhancement.enhancer.aenhance_query", _enhance)
    monkeypatch.setattr("modules.retrieval.retriever.aretrieve_shia_documents", _retrieve_shia)
    return calls


@pytest.mark.parametrize("level,expected", [("quick", 3), ("high", 5)])
def test_fallback_retrieval_uses_effort_level_doc_count(monkeypatch, level, expected):
    calls = _stub_fallback_modules(monkeypatch)
    agent = _agent(monkeypatch, effort_level=level)
    state = _state(agent)
    out = asyncio.run(agent._fallback_retrieval_node(state))
    assert [n for _query, n in calls["retrieve"]] == [expected]
    assert len(out["retrieved_docs"]) == expected


def _translate_then_enhance(i: int) -> AIMessage:
    # A planner that spends both quick calls before retrieving anything.
    if i == 1:
        return AIMessage(
            content="",
            tool_calls=[{"name": "translate_to_english_tool", "args": {"text": "sabr kya hai"}, "id": "t-1"}],
        )
    if i == 2:
        return AIMessage(
            content="",
            tool_calls=[{"name": "enhance_query_tool", "args": {"query": "What is patience?"}, "id": "e-1"}],
        )
    return _always_retrieve(i)


def test_quick_budget_spent_before_retrieval_falls_back_to_grounded_retrieval(monkeypatch):
    calls = _stub_fallback_modules(monkeypatch)
    planner_calls, tool_log, final = asyncio.run(
        _run_graph("quick", monkeypatch, _translate_then_enhance, query="sabr kya hai")
    )
    # Two planner calls only; the third visit makes no LLM call.
    assert len(planner_calls) == 2
    assert [t[0] for t in tool_log] == ["translate", "enhance"]
    # The deterministic fallback retrieved at the quick Shia count ...
    assert [n for _query, n in calls["retrieve"]] == [3]
    assert len(final["retrieved_docs"]) == 3
    # ... so the turn is grounded and ends without the max-iterations error.
    assert not any("Max iterations" in e for e in final.get("errors", []))
    assert not final.get("should_end")


def test_high_translate_enhance_retrieve_is_unchanged(monkeypatch):
    calls = _stub_fallback_modules(monkeypatch)
    planner_calls, tool_log, _final = asyncio.run(
        _run_graph("high", monkeypatch, _translate_then_enhance, query="sabr kya hai")
    )
    # High keeps its 3-call budget: the planner itself retrieves on call 3.
    assert len(planner_calls) == 3
    assert [t[0] for t in tool_log] == ["translate", "enhance", "shia"]
    assert calls["retrieve"] == []
