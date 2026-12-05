"""Unit tests for modules/fiqh/sea.py — all LLM calls are mocked."""
from __future__ import annotations
import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

import json

import anthropic
import httpx
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from langchain_core.messages import AIMessage

import core.config as config
from core import chat_models
from core.token_telemetry import reset_usage_accumulator, restore_usage_accumulator, snapshot_usage
from modules.fiqh.sea import aassess_evidence, assess_evidence, SEAResult, Finding

_USAGE = {"input_tokens": 200, "output_tokens": 50, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}


def _msg(content, stop_reason="end_turn") -> AIMessage:
    return AIMessage(content=content, response_metadata={"stop_reason": stop_reason, "usage": dict(_USAGE)})


def _mock_sea_model(return_value):
    """Helper: mock model whose bind(...) result returns an AIMessage with the
    JSON for `return_value` (an SEAResult) or `return_value` itself (an AIMessage)."""
    response = return_value if isinstance(return_value, AIMessage) else _msg(return_value.model_dump_json())
    mock_model = MagicMock()
    bound = MagicMock()
    mock_model.bind.return_value = bound
    bound.invoke.return_value = response
    bound.ainvoke = AsyncMock(return_value=response)
    return mock_model


def _raising_sea_model(exc):
    mock_model = MagicMock()
    bound = MagicMock()
    mock_model.bind.return_value = bound
    bound.invoke.side_effect = exc
    bound.ainvoke = AsyncMock(side_effect=exc)
    return mock_model


def _make_doc(chunk_id: str) -> dict:
    """Helper: create a minimal doc dict with the given chunk_id."""
    return {
        "chunk_id": chunk_id,
        "metadata": {
            "source_book": "Islamic Laws",
            "chapter": "Ch1",
            "section": "S1",
            "ruling_number": "001",
            "text_en": f"text for {chunk_id}",
        },
        "page_content": f"text for {chunk_id}",
    }


class TestSEAModels:
    def test_finding_is_valid_pydantic_model(self):
        """Finding can be instantiated with required fields."""
        f = Finding(
            description="Is wudu required before salah?",
            confirmed=True,
            citation="Wudu is obligatory before prayer.",
            gap_summary="",
        )
        assert f.description == "Is wudu required before salah?"
        assert f.confirmed is True
        assert f.citation == "Wudu is obligatory before prayer."
        assert f.gap_summary == ""

    def test_finding_unconfirmed_has_empty_citation(self):
        """Unconfirmed Finding should have empty citation and non-empty gap_summary."""
        f = Finding(
            description="What is the ruling on salah during travel?",
            confirmed=False,
            citation="",
            gap_summary="No ruling found about travel prayer shortening.",
        )
        assert f.confirmed is False
        assert f.citation == ""
        assert f.gap_summary != ""

    def test_searesult_is_valid_pydantic_model_sufficient(self):
        """SEAResult with SUFFICIENT verdict can be instantiated."""
        result = SEAResult(
            findings=[
                Finding(
                    description="Is pork haram?",
                    confirmed=True,
                    citation="Pork is haram.",
                    gap_summary="",
                )
            ],
            verdict="SUFFICIENT",
            confirmed_facts=["Pork is haram per Sistani's ruling."],
            gaps=[],
        )
        assert result.verdict == "SUFFICIENT"
        assert len(result.confirmed_facts) == 1
        assert result.gaps == []

    def test_searesult_is_valid_pydantic_model_insufficient(self):
        """SEAResult with INSUFFICIENT verdict can be instantiated."""
        result = SEAResult(
            findings=[],
            verdict="INSUFFICIENT",
            confirmed_facts=[],
            gaps=["No ruling found for query."],
        )
        assert result.verdict == "INSUFFICIENT"
        assert len(result.gaps) == 1

    def test_searesult_verdict_rejects_invalid_literal(self):
        """SEAResult.verdict only accepts 'SUFFICIENT' or 'INSUFFICIENT'."""
        with pytest.raises(Exception):
            SEAResult(
                findings=[],
                verdict="MAYBE",  # type: ignore[arg-type]
                confirmed_facts=[],
                gaps=[],
            )


class TestAssessEvidence:
    def test_returns_structured_result_on_success(self):
        """assess_evidence passes through a complete SEAResult from the LLM."""
        expected = SEAResult(
            findings=[
                Finding(
                    description="Is wudu required before salah?",
                    confirmed=True,
                    citation="Wudu is required before salah.",
                    gap_summary="",
                )
            ],
            verdict="SUFFICIENT",
            confirmed_facts=["Wudu is required before salah."],
            gaps=[],
        )
        with patch(
            "modules.fiqh.sea.chat_models.get_sea_model",
            return_value=_mock_sea_model(expected),
        ):
            result = assess_evidence("Is wudu required?", [_make_doc("chunk_1")])
        assert result == expected

    def test_returns_fallback_on_llm_exception(self):
        """assess_evidence returns INSUFFICIENT fallback when LLM raises."""
        mock_model = _raising_sea_model(Exception("API failure"))

        with patch(
            "modules.fiqh.sea.chat_models.get_sea_model",
            return_value=mock_model,
        ):
            result = assess_evidence("Is wudu required?", [_make_doc("chunk_1")])

        assert result.verdict == "INSUFFICIENT"
        assert result.findings == []
        assert result.confirmed_facts == []
        assert "Is wudu required?" in result.gaps

    def test_fallback_contains_query_in_gaps(self):
        """Fallback SEAResult has the original query in gaps list."""
        query = "What breaks my wudu?"
        mock_model = _raising_sea_model(RuntimeError("network error"))

        with patch(
            "modules.fiqh.sea.chat_models.get_sea_model",
            return_value=mock_model,
        ):
            result = assess_evidence(query, [_make_doc("chunk_1")])

        assert query in result.gaps

    def test_empty_docs_returns_fallback_no_crash(self):
        """assess_evidence with empty docs list does not crash — returns fallback."""
        mock_model = _raising_sea_model(Exception("no docs"))

        with patch(
            "modules.fiqh.sea.chat_models.get_sea_model",
            return_value=mock_model,
        ):
            result = assess_evidence("test query", [])

        assert isinstance(result, SEAResult)
        assert result.verdict == "INSUFFICIENT"

    def test_binds_json_schema_output_and_not_with_structured_output(self):
        """DEE-72: assess_evidence binds a JSON-schema output_config.format for
        SEAResult and never calls with_structured_output (forced tool_choice)."""
        expected = SEAResult(
            findings=[],
            verdict="INSUFFICIENT",
            confirmed_facts=[],
            gaps=["gap"],
        )
        mock_model = _mock_sea_model(expected)

        with patch(
            "modules.fiqh.sea.chat_models.get_sea_model",
            return_value=mock_model,
        ):
            assess_evidence("test query", [_make_doc("chunk_1")])

        mock_model.with_structured_output.assert_not_called()
        (kwargs,) = [c.kwargs for c in mock_model.bind.call_args_list]
        fmt = kwargs["output_config"]["format"]
        assert fmt["type"] == "json_schema"
        assert fmt["schema"]["additionalProperties"] is False
        assert "findings" in fmt["schema"]["properties"]

    def test_sufficient_verdict_when_all_findings_confirmed(self):
        """SUFFICIENT verdict is valid when all findings are confirmed."""
        sufficient_result = SEAResult(
            findings=[
                Finding(
                    description="finding 1",
                    confirmed=True,
                    citation="quote 1",
                    gap_summary="",
                ),
                Finding(
                    description="finding 2",
                    confirmed=True,
                    citation="quote 2",
                    gap_summary="",
                ),
            ],
            verdict="SUFFICIENT",
            confirmed_facts=["fact 1", "fact 2"],
            gaps=[],
        )
        with patch(
            "modules.fiqh.sea.chat_models.get_sea_model",
            return_value=_mock_sea_model(sufficient_result),
        ):
            result = assess_evidence("complex query", [_make_doc("chunk_1")])
        assert result.verdict == "SUFFICIENT"
        assert all(f.confirmed for f in result.findings)

    def test_insufficient_verdict_when_any_finding_unconfirmed(self):
        """INSUFFICIENT verdict is valid when any finding is unconfirmed."""
        insufficient_result = SEAResult(
            findings=[
                Finding(
                    description="finding 1",
                    confirmed=True,
                    citation="quote 1",
                    gap_summary="",
                ),
                Finding(
                    description="finding 2",
                    confirmed=False,
                    citation="",
                    gap_summary="no ruling found",
                ),
            ],
            verdict="INSUFFICIENT",
            confirmed_facts=["fact 1"],
            gaps=["no ruling for finding 2"],
        )
        with patch(
            "modules.fiqh.sea.chat_models.get_sea_model",
            return_value=_mock_sea_model(insufficient_result),
        ):
            result = assess_evidence("multi-part query", [_make_doc("chunk_1")])
        assert result.verdict == "INSUFFICIENT"
        assert len(result.gaps) >= 1

    def test_never_raises(self):
        """assess_evidence must never raise under any condition."""
        mock_model = MagicMock()
        mock_model.bind.side_effect = Exception("unexpected error")

        with patch(
            "modules.fiqh.sea.chat_models.get_sea_model",
            return_value=mock_model,
        ):
            # Must not raise
            result = assess_evidence("any query", [_make_doc("chunk_1")])
        assert isinstance(result, SEAResult)
        assert result.verdict == "INSUFFICIENT"


_GOOD = SEAResult(
    findings=[Finding(description="d", confirmed=True, citation="c", gap_summary="")],
    verdict="SUFFICIENT",
    confirmed_facts=["c"],
    gaps=[],
)


class TestSEAFailureModes:
    @pytest.mark.parametrize("response", [
        _msg(_GOOD.model_dump_json(), stop_reason="refusal"),
        _msg([], stop_reason="refusal"),
        _msg(_GOOD.model_dump_json()[:-10]),  # truncated JSON (max_tokens)
        _msg(""),
    ])
    def test_sync_fallback(self, response):
        with patch("modules.fiqh.sea.chat_models.get_sea_model", return_value=_mock_sea_model(response)):
            result = assess_evidence("q", [_make_doc("c1")])
        assert result.verdict == "INSUFFICIENT"
        assert result.gaps == ["q"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", [
        _msg(_GOOD.model_dump_json(), stop_reason="refusal"),
        _msg(_GOOD.model_dump_json()[:-10]),
    ])
    async def test_async_fallback(self, response):
        with patch("modules.fiqh.sea.chat_models.get_sea_model", return_value=_mock_sea_model(response)):
            result = await aassess_evidence("q", [_make_doc("c1")])
        assert result.verdict == "INSUFFICIENT"
        assert result.gaps == ["q"]

    @pytest.mark.asyncio
    async def test_async_exception_fallback(self):
        with patch("modules.fiqh.sea.chat_models.get_sea_model", return_value=_raising_sea_model(RuntimeError("x"))):
            result = await aassess_evidence("q", [_make_doc("c1")])
        assert result.verdict == "INSUFFICIENT"

    @pytest.mark.asyncio
    async def test_async_success_and_list_content(self):
        content = [{"type": "thinking", "thinking": "t", "signature": "s"},
                   {"type": "text", "text": _GOOD.model_dump_json()}]
        with patch("modules.fiqh.sea.chat_models.get_sea_model", return_value=_mock_sea_model(_msg(content))):
            result = await aassess_evidence("q", [_make_doc("c1")])
        assert result == _GOOD

    @pytest.mark.asyncio
    async def test_telemetry_recorded_even_when_parsing_fails(self):
        token = reset_usage_accumulator()
        try:
            with patch("modules.fiqh.sea.chat_models.get_sea_model",
                       return_value=_mock_sea_model(_msg('{"findings": ['))):
                await aassess_evidence("q", [_make_doc("c1")])
            usage = snapshot_usage()
        finally:
            restore_usage_accumulator(token)
        assert usage["fiqh_sea"]["calls"] == 1
        assert usage["fiqh_sea"]["output_tokens"] == 50


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id,expected_effort", [
    ("claude-sonnet-5-5", "high"),
    ("claude-haiku-5-5", "medium"),
    ("claude-sonnet-4-6", None),
    ("claude-haiku-4-5-20251001", None),
])
async def test_wire_payload_format_and_effort(monkeypatch, model_id, expected_effort):
    """Real ChatAnthropic + httpx.MockTransport (no network)."""
    monkeypatch.setattr(config, "LARGE_LLM", model_id)
    model = chat_models.get_sea_model()
    seen = []

    def handler(request):
        seen.append({"body": json.loads(request.content), "headers": dict(request.headers)})
        return httpx.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": model_id,
            "content": [{"type": "text", "text": _GOOD.model_dump_json()}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 3},
        })

    model.__dict__["_async_client"] = anthropic.AsyncAnthropic(
        api_key="offline", base_url="https://mock.invalid", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    with patch("modules.fiqh.sea.chat_models.get_sea_model", return_value=model):
        result = await aassess_evidence("q", [_make_doc("c1")])
    assert result == _GOOD
    body = seen[0]["body"]
    oc = body["output_config"]
    assert oc["format"]["type"] == "json_schema"
    if expected_effort:
        assert oc["effort"] == expected_effort
    else:
        assert set(oc) == {"format"}
    assert body["max_tokens"] == 6000
    for key in ("tool_choice", "tools", "temperature"):
        assert key not in body
    assert "anthropic-beta" not in seen[0]["headers"]
