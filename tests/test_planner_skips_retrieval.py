"""Regression: follow-up where the planner returns no tool_calls.

Observed 2026-12-15 on iOS: turn 2 "Can you summarize that in two sentences?"
after a Tawheed answer. The planner (no tool_calls, no docs) routed to END
via "no evidence" and the streaming pipeline emitted the canned
"couldn't retrieve enough information" fallback. The fix runs a
deterministic, history-aware fallback retrieval (enhance -> Shia retrieval)
and then generates normally, on both the streaming and non-streaming paths.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableLambda

from agents.config.agent_config import AgentConfig
from agents.core.chat_agent import ChatAgent
from agents.state.chat_state import create_initial_state
from core import pipeline_langgraph

FOLLOW_UP = "Can you summarize that in two sentences?"
ENHANCED = "Summary of Tawheed, the oneness of God in Islam"
HISTORY = [
    HumanMessage(content="Explain the concept of Tawheed"),
    AIMessage(content="Tawheed is the oneness of God..."),
]
DOC = {
    "hadith_id": "h-tawheed-1",
    "metadata": {"hadith_id": "h-tawheed-1", "sect": "shia", "reference": "Al-Kafi"},
    "page_content_en": "God is One, there is nothing like Him.",
}


class _NoToolPlanner:
    """Planner that judges a summary needs no retrieval (no tool_calls)."""

    def __init__(self) -> None:
        self.calls: List[list] = []

    async def ainvoke(self, messages):
        self.calls.append(list(messages))
        return AIMessage(content="I can summarize from the conversation.")


class _FakeHistory:
    async def aget_messages(self):
        return list(HISTORY)


def _install_stubs(monkeypatch) -> Dict[str, Any]:
    captured: Dict[str, Any] = {"enhance": [], "retrieve": [], "gen_history": None}
    planner = _NoToolPlanner()
    captured["planner"] = planner

    async def _intent(query, session_id=None):
        return "islamic"

    async def _fiqh(query):
        return "OUT_OF_SCOPE_FIQH"

    async def _enhance(query, session_id=None):
        captured["enhance"].append((query, session_id))
        return ENHANCED

    async def _retrieve_shia(query, no_of_docs):
        captured["retrieve"].append((query, no_of_docs))
        return [dict(DOC)]

    def _generator_messages(query, references, target_language, chat_history=None):
        captured["gen_history"] = chat_history
        captured["gen_references"] = references
        return [HumanMessage(content=query)]

    monkeypatch.setattr(ChatAgent, "_create_llm_with_tools", lambda self: planner)
    monkeypatch.setattr("modules.classification.classifier.aclassify_intent", _intent)
    monkeypatch.setattr("modules.fiqh.classifier.aclassify_fiqh_query", _fiqh)
    monkeypatch.setattr("modules.enhancement.enhancer.aenhance_query", _enhance)
    monkeypatch.setattr("modules.retrieval.retriever.aretrieve_shia_documents", _retrieve_shia)
    monkeypatch.setattr("core.memory.amake_history", lambda session_id: _FakeHistory())
    monkeypatch.setattr("core.prompt_templates.generator_messages", _generator_messages)
    monkeypatch.setattr(
        "core.chat_models.get_generator_model",
        lambda: RunnableLambda(lambda _msgs: AIMessage(content="Tawheed means God is One.")),
    )
    return captured


def _assert_grounded_fallback(captured: Dict[str, Any]) -> None:
    # Enhancement ran with the runtime session (history-aware query) ...
    assert captured["enhance"] == [(FOLLOW_UP, "runtime-key")]
    # ... and the fallback retrieved with the enhanced query and default count.
    assert captured["retrieve"] == [(ENHANCED, AgentConfig().retrieval.shia_doc_count)]
    # Generation saw the chat history.
    assert captured["gen_history"] and captured["gen_history"][0].content == HISTORY[0].content


def test_should_continue_routes_to_fallback_when_planner_skips_retrieval(monkeypatch):
    monkeypatch.setattr(ChatAgent, "_create_llm_with_tools", lambda self: _NoToolPlanner())
    agent = ChatAgent(AgentConfig())
    state = create_initial_state(
        user_query=FOLLOW_UP,
        session_id="runtime-key",
        config=agent.config.to_dict(),
        initial_messages=list(HISTORY),
    )
    state["messages"].append(AIMessage(content="No tools needed."))
    assert agent._should_continue(state) == "fallback_retrieval"

    # A retrieval that was attempted and came back empty keeps the old
    # "no evidence" ending (callers report the retrieval failure).
    state["retrieval_attempts"].append({"source": "shia", "count": 0, "success": False})
    assert agent._should_continue(state) == "end"


def test_nonstreaming_follow_up_without_tool_calls_generates_grounded_answer(monkeypatch):
    captured = _install_stubs(monkeypatch)

    result = asyncio.run(
        pipeline_langgraph.chat_pipeline_agentic(
            user_query=FOLLOW_UP,
            session_id="runtime-key",
            target_language="english",
        )
    )

    assert result["response"] == "Tawheed means God is One."
    assert [d["hadith_id"] for d in result["retrieved_docs"]] == ["h-tawheed-1"]
    assert result["metadata"]["retrieval_completed"] is True
    _assert_grounded_fallback(captured)

    # DEE-60: the planner was called once; nothing beyond its own reply was
    # appended to the message list, and no full-doc JSON leaked into it.
    assert len(captured["planner"].calls) == 1


def test_streaming_follow_up_without_tool_calls_streams_grounded_answer(monkeypatch):
    captured = _install_stubs(monkeypatch)
    append_calls: list = []

    async def _record(**kwargs):
        append_calls.append(kwargs)

    monkeypatch.setattr(
        "services.chat_persistence_service.aappend_turn_to_runtime_history", _record
    )

    async def _run() -> str:
        response = await pipeline_langgraph.chat_pipeline_streaming_agentic(
            user_query=FOLLOW_UP,
            session_id="runtime-key",
            target_language="english",
        )
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk)
        return "".join(chunks)

    output = asyncio.run(_run())

    assert "couldn't retrieve enough information" not in output
    assert "Tawheed means God is One." in output
    assert "event: hadith_references" in output
    assert append_calls and append_calls[0]["assistant_text"] == "Tawheed means God is One."
    _assert_grounded_fallback(captured)
    assert len(captured["planner"].calls) == 1


def test_fallback_node_keeps_messages_append_only_and_compact(monkeypatch):
    captured = _install_stubs(monkeypatch)
    agent = ChatAgent(AgentConfig())
    state = create_initial_state(
        user_query=FOLLOW_UP,
        session_id="runtime-key",
        config=agent.config.to_dict(),
        initial_messages=list(HISTORY),
    )
    before = list(state["messages"])

    out = asyncio.run(agent._fallback_retrieval_node(state))

    assert out["messages"] == before  # nothing appended to the planner view
    assert out["retrieved_docs"][0]["hadith_id"] == "h-tawheed-1"
    assert out["working_query"] == ENHANCED and out["query_enhanced"] is True
    assert out["ready_to_answer"] is True
    assert agent._route_after_fallback_retrieval(out) == "generate"
    out["streaming_mode"] = True
    assert agent._route_after_fallback_retrieval(out) == "end"
    assert captured["retrieve"]
