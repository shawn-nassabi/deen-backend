"""Unit tests for modules/fiqh/classifier.py — all LLM calls are mocked.

DEE-72: the classifier uses JSON-schema structured output (output_config.format)
through core.chat_models.bind_json_schema instead of with_structured_output
(which forces tool_choice), and fails closed with CLASSIFICATION_FAILED.
"""
from __future__ import annotations
import json
import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

import anthropic
import httpx
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage

import core.config as config
from core import chat_models
from core.token_telemetry import reset_usage_accumulator, restore_usage_accumulator, snapshot_usage
from modules.fiqh.classifier import (
    CLASSIFICATION_FAILED,
    FiqhCategory,
    VALID_CATEGORIES,
    aclassify_fiqh_query,
    classify_fiqh_query,
)

_USAGE = {"input_tokens": 100, "output_tokens": 5, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}


def _msg(content, stop_reason="end_turn") -> AIMessage:
    return AIMessage(content=content, response_metadata={"stop_reason": stop_reason, "usage": dict(_USAGE)})


def _mock_classifier_model(response=None, *, side_effect=None) -> MagicMock:
    """Helper: mock model whose bind(...) result returns `response` from invoke/ainvoke."""
    mock_model = MagicMock()
    bound = MagicMock()
    mock_model.bind.return_value = bound
    if side_effect is not None:
        bound.invoke.side_effect = side_effect
        bound.ainvoke = AsyncMock(side_effect=side_effect)
    else:
        bound.invoke.return_value = response
        bound.ainvoke = AsyncMock(return_value=response)
    return mock_model


def _category_json(category: str) -> str:
    return json.dumps({"category": category})


class TestValidCategories:
    def test_valid_categories_contains_exactly_6_entries(self):
        assert len(VALID_CATEGORIES) == 6

    def test_valid_categories_contains_expected_strings(self):
        expected = {"VALID_OBVIOUS", "VALID_SMALL", "VALID_LARGE",
                    "VALID_REASONER", "OUT_OF_SCOPE_FIQH", "UNETHICAL"}
        assert VALID_CATEGORIES == expected

    def test_classification_failed_is_not_a_category(self):
        assert CLASSIFICATION_FAILED == "CLASSIFICATION_FAILED"
        assert CLASSIFICATION_FAILED not in VALID_CATEGORIES
        with pytest.raises(Exception):
            FiqhCategory(category=CLASSIFICATION_FAILED)


_ALL = ["VALID_OBVIOUS", "VALID_SMALL", "VALID_LARGE", "VALID_REASONER", "OUT_OF_SCOPE_FIQH", "UNETHICAL"]


class TestClassifyFiqhQuery:
    @pytest.mark.parametrize("category_str", _ALL)
    def test_returns_correct_category_for_valid_llm_output(self, category_str):
        with patch("modules.fiqh.classifier.chat_models.get_classifier_model",
                   return_value=_mock_classifier_model(_msg(_category_json(category_str)))):
            result = classify_fiqh_query("test query")
        assert result == category_str

    def test_list_content_is_parsed(self):
        content = [{"type": "thinking", "thinking": "t", "signature": "s"},
                   {"type": "text", "text": _category_json("VALID_SMALL")}]
        with patch("modules.fiqh.classifier.chat_models.get_classifier_model",
                   return_value=_mock_classifier_model(_msg(content))):
            assert classify_fiqh_query("q") == "VALID_SMALL"

    def test_returns_out_of_scope_on_exception(self):
        # DEE-72: an exception now fails closed instead of OUT_OF_SCOPE_FIQH.
        with patch("modules.fiqh.classifier.chat_models.get_classifier_model",
                   return_value=_mock_classifier_model(side_effect=Exception("validation error"))):
            result = classify_fiqh_query("test query")
        assert result == CLASSIFICATION_FAILED

    @pytest.mark.parametrize("response", [
        _msg('{"category": "VALID_SMALL"'),       # truncated JSON
        _msg("VALID_SMALL"),                      # not JSON
        _msg(_category_json("SOMETHING_ELSE")),   # outside the Literal
        _msg(""),
    ])
    def test_fails_closed_on_bad_output(self, response):
        with patch("modules.fiqh.classifier.chat_models.get_classifier_model",
                   return_value=_mock_classifier_model(response)):
            assert classify_fiqh_query("q") == CLASSIFICATION_FAILED

    @pytest.mark.parametrize("response", [
        _msg(_category_json("VALID_SMALL"), stop_reason="refusal"),
        _msg([], stop_reason="refusal"),
    ])
    def test_refusal_routes_as_unethical(self, response):
        # A refusal is not an outage ("try again" would repeat forever): it
        # takes the UNETHICAL decline route, never the general agent.
        with patch("modules.fiqh.classifier.chat_models.get_classifier_model",
                   return_value=_mock_classifier_model(response)):
            assert classify_fiqh_query("q") == "UNETHICAL"

    def test_never_raises(self):
        with patch("modules.fiqh.classifier.chat_models.get_classifier_model",
                   return_value=_mock_classifier_model(side_effect=RuntimeError("network failure"))):
            result = classify_fiqh_query("any query")
        assert result in VALID_CATEGORIES | {CLASSIFICATION_FAILED}

    def test_uses_json_schema_output_not_with_structured_output(self):
        mock_model = _mock_classifier_model(_msg(_category_json("VALID_OBVIOUS")))
        with patch("modules.fiqh.classifier.chat_models.get_classifier_model", return_value=mock_model):
            classify_fiqh_query("q")
        mock_model.with_structured_output.assert_not_called()
        (kwargs,) = [c.kwargs for c in mock_model.bind.call_args_list]
        fmt = kwargs["output_config"]["format"]
        assert fmt["type"] == "json_schema"
        assert fmt["schema"]["additionalProperties"] is False
        assert set(fmt["schema"]["properties"]["category"]["enum"]) == VALID_CATEGORIES


class TestAclassifyFiqhQuery:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("category_str", _ALL)
    async def test_valid(self, category_str):
        with patch("modules.fiqh.classifier.chat_models.get_classifier_model",
                   return_value=_mock_classifier_model(_msg(_category_json(category_str)))):
            assert await aclassify_fiqh_query("q") == category_str

    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", [
        _msg('{"category":'),
        _msg(_category_json("NOPE")),
    ])
    async def test_fails_closed_on_bad_output(self, response):
        with patch("modules.fiqh.classifier.chat_models.get_classifier_model",
                   return_value=_mock_classifier_model(response)):
            assert await aclassify_fiqh_query("q") == CLASSIFICATION_FAILED

    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", [
        _msg(_category_json("VALID_SMALL"), stop_reason="refusal"),
        _msg([], stop_reason="refusal"),
    ])
    async def test_refusal_routes_as_unethical(self, response):
        with patch("modules.fiqh.classifier.chat_models.get_classifier_model",
                   return_value=_mock_classifier_model(response)):
            assert await aclassify_fiqh_query("q") == "UNETHICAL"

    @pytest.mark.asyncio
    async def test_fails_closed_on_exception(self):
        with patch("modules.fiqh.classifier.chat_models.get_classifier_model",
                   return_value=_mock_classifier_model(side_effect=RuntimeError("boom"))):
            assert await aclassify_fiqh_query("q") == CLASSIFICATION_FAILED

    @pytest.mark.asyncio
    async def test_telemetry_recorded_even_when_parsing_fails(self):
        token = reset_usage_accumulator()
        try:
            with patch("modules.fiqh.classifier.chat_models.get_classifier_model",
                       return_value=_mock_classifier_model(_msg("not json"))):
                assert await aclassify_fiqh_query("q") == CLASSIFICATION_FAILED
            usage = snapshot_usage()
        finally:
            restore_usage_accumulator(token)
        assert usage["fiqh_classifier"]["calls"] == 1
        assert usage["fiqh_classifier"]["input_tokens"] == 100

    def test_sync_telemetry_recorded_even_when_parsing_fails(self):
        token = reset_usage_accumulator()
        try:
            with patch("modules.fiqh.classifier.chat_models.get_classifier_model",
                       return_value=_mock_classifier_model(_msg("", stop_reason="refusal"))):
                assert classify_fiqh_query("q") == "UNETHICAL"
            usage = snapshot_usage()
        finally:
            restore_usage_accumulator(token)
        assert usage["fiqh_classifier"]["calls"] == 1


# ---------------------------------------------------------------------------
# Wire payload through a real ChatAnthropic + httpx.MockTransport (no network)
# ---------------------------------------------------------------------------

def _recording_model(monkeypatch, model_id: str, reply_text: str):
    monkeypatch.setattr(config, "LARGE_LLM", model_id)
    model = chat_models.get_classifier_model()
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"body": json.loads(request.content), "headers": dict(request.headers)})
        return httpx.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": model_id,
            "content": [{"type": "text", "text": reply_text}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 3},
        })

    transport = httpx.MockTransport(handler)
    model.__dict__["_async_client"] = anthropic.AsyncAnthropic(
        api_key="offline", base_url="https://mock.invalid", max_retries=0,
        http_client=httpx.AsyncClient(transport=transport),
    )
    model.__dict__["_client"] = anthropic.Anthropic(
        api_key="offline", base_url="https://mock.invalid", max_retries=0,
        http_client=httpx.Client(transport=transport),
    )
    return model, seen


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id,expected_effort", [
    ("claude-sonnet-5-5", "high"),
    ("claude-haiku-5-5", "medium"),
    ("claude-sonnet-4-6", None),
    ("claude-haiku-4-5-20251001", None),
])
async def test_wire_payload_format_and_effort(monkeypatch, model_id, expected_effort):
    model, seen = _recording_model(monkeypatch, model_id, _category_json("VALID_LARGE"))
    with patch("modules.fiqh.classifier.chat_models.get_classifier_model", return_value=model):
        assert await aclassify_fiqh_query("q") == "VALID_LARGE"
        assert classify_fiqh_query("q") == "VALID_LARGE"
    assert len(seen) == 2
    for req in seen:
        body = req["body"]
        oc = body["output_config"]
        assert oc["format"]["type"] == "json_schema"
        if expected_effort:
            assert oc["effort"] == expected_effort
        else:
            assert set(oc) == {"format"}
        assert "tool_choice" not in body
        assert "tools" not in body
        assert "temperature" not in body
        assert "anthropic-beta" not in req["headers"]
