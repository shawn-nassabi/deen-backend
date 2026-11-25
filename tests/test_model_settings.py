"""Offline request-payload tests for per-model Anthropic settings (DEE-72).

Builds the real request payload with ChatAnthropic._get_request_payload (no
network) for every chat_models getter, for each of the four supported models
plus an unknown one, in either slot.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Literal

import pytest
from langchain_core.messages import HumanMessage
from pydantic import BaseModel

import core.config as config
from core import chat_models
from core.chat_models import anthropic_request_kwargs, bind_json_schema

SONNET_55 = "claude-sonnet-5-5"
HAIKU_55 = "claude-haiku-5-5"
SONNET_46 = "claude-sonnet-4-6"
HAIKU_45 = "claude-haiku-4-5-20251001"
HAIKU_45_BARE = "claude-haiku-4-5"
UNKNOWN = "claude-opus-4-6"

LARGE_GETTERS = ["get_generator_model", "get_classifier_model", "get_sea_model", "get_translator_model"]
SMALL_GETTERS = ["get_enhancer_model"]
ALL_GETTERS = LARGE_GETTERS + SMALL_GETTERS

FORBIDDEN = ("temperature", "top_p", "top_k", "tool_choice", "betas")

_PROJECT_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))


def _payload(model, **kwargs) -> dict:
    return model._get_request_payload([HumanMessage(content="hi")], **kwargs)


def _set_models(monkeypatch, large: str, small: str) -> None:
    monkeypatch.setattr(config, "LARGE_LLM", large)
    monkeypatch.setattr(config, "SMALL_LLM", small)


def _assert_5_5(payload: dict, model: str) -> None:
    if model == SONNET_55:
        assert payload["thinking"] == {"type": "between_tools"}
        assert payload["output_config"] == {"effort": config.SONNET_5_5_EFFORT}
    else:
        assert payload["thinking"] == {"type": "disabled"}
        assert payload["output_config"] == {"effort": config.HAIKU_5_5_EFFORT}
    for key in FORBIDDEN:
        assert key not in payload, f"{key} must not be sent to {model}"


def _assert_legacy(payload: dict, *, temperature) -> None:
    assert "thinking" not in payload
    assert "output_config" not in payload
    assert "tool_choice" not in payload
    assert "betas" not in payload
    if temperature is None:
        assert "temperature" not in payload
    else:
        assert payload["temperature"] == temperature


def _expected_temperature(getter: str):
    return 0 if getter == "get_translator_model" else None


# ---------------------------------------------------------------------------
# Default effort values
# ---------------------------------------------------------------------------

def test_default_efforts():
    assert config.SONNET_5_5_EFFORT == "high"
    assert config.HAIKU_5_5_EFFORT == "medium"


# ---------------------------------------------------------------------------
# Each getter, each model, each slot
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("getter", LARGE_GETTERS)
@pytest.mark.parametrize("model", [SONNET_55, HAIKU_55])
def test_large_getters_5_5(monkeypatch, getter, model):
    _set_models(monkeypatch, model, HAIKU_45)
    payload = _payload(getattr(chat_models, getter)())
    assert payload["model"] == model
    _assert_5_5(payload, model)


@pytest.mark.parametrize("getter", SMALL_GETTERS)
@pytest.mark.parametrize("model", [SONNET_55, HAIKU_55])
def test_small_getter_5_5(monkeypatch, getter, model):
    _set_models(monkeypatch, SONNET_46, model)
    payload = _payload(getattr(chat_models, getter)())
    assert payload["model"] == model
    _assert_5_5(payload, model)


@pytest.mark.parametrize("getter", LARGE_GETTERS)
@pytest.mark.parametrize("model", [SONNET_46, HAIKU_45, HAIKU_45_BARE])
def test_large_getters_legacy(monkeypatch, getter, model):
    _set_models(monkeypatch, model, HAIKU_55)
    payload = _payload(getattr(chat_models, getter)())
    assert payload["model"] == model
    _assert_legacy(payload, temperature=_expected_temperature(getter))


@pytest.mark.parametrize("model", [SONNET_46, HAIKU_45, HAIKU_45_BARE])
def test_small_getter_legacy(monkeypatch, model):
    _set_models(monkeypatch, SONNET_55, model)
    payload = _payload(chat_models.get_enhancer_model())
    assert payload["model"] == model
    _assert_legacy(payload, temperature=None)


@pytest.mark.parametrize("getter", ALL_GETTERS)
def test_unknown_model_gets_no_extra_settings(monkeypatch, getter):
    _set_models(monkeypatch, UNKNOWN, UNKNOWN)
    payload = _payload(getattr(chat_models, getter)())
    assert payload["model"] == UNKNOWN
    for key in ("thinking", "output_config", *FORBIDDEN):
        assert key not in payload


def test_cross_pairing_haiku_large_sonnet_small(monkeypatch):
    _set_models(monkeypatch, HAIKU_55, SONNET_55)
    _assert_5_5(_payload(chat_models.get_generator_model()), HAIKU_55)
    _assert_5_5(_payload(chat_models.get_enhancer_model()), SONNET_55)


def test_large_rolled_back_alone(monkeypatch):
    _set_models(monkeypatch, SONNET_46, HAIKU_55)
    _assert_legacy(_payload(chat_models.get_generator_model()), temperature=None)
    _assert_legacy(_payload(chat_models.get_translator_model()), temperature=0)
    _assert_5_5(_payload(chat_models.get_enhancer_model()), HAIKU_55)


def test_small_rolled_back_alone(monkeypatch):
    _set_models(monkeypatch, SONNET_55, HAIKU_45)
    _assert_5_5(_payload(chat_models.get_generator_model()), SONNET_55)
    _assert_5_5(_payload(chat_models.get_translator_model()), SONNET_55)
    _assert_legacy(_payload(chat_models.get_enhancer_model()), temperature=None)


# ---------------------------------------------------------------------------
# max_tokens / timeouts
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "getter,max_tokens,timeout",
    [
        ("get_generator_model", 8000, 120),
        ("get_sea_model", 6000, 120),
        ("get_translator_model", 2048, 60),
        ("get_enhancer_model", 1024, 60),
        ("get_classifier_model", 2048, 60),
    ],
)
def test_max_tokens_and_timeouts(monkeypatch, getter, max_tokens, timeout):
    _set_models(monkeypatch, SONNET_55, HAIKU_55)
    model = getattr(chat_models, getter)()
    assert _payload(model)["max_tokens"] == max_tokens
    assert model.default_request_timeout == timeout
    assert model.max_retries == 2


# ---------------------------------------------------------------------------
# anthropic_request_kwargs directly
# ---------------------------------------------------------------------------

def test_request_kwargs_fresh_dicts():
    a = anthropic_request_kwargs(SONNET_55)
    a["thinking"]["type"] = "mutated"
    a["model_kwargs"]["output_config"]["effort"] = "low"
    b = anthropic_request_kwargs(SONNET_55)
    assert b["thinking"] == {"type": "between_tools"}
    assert b["model_kwargs"]["output_config"] == {"effort": "high"}


def test_request_kwargs_drops_temperature_on_5_5_and_unknown():
    assert "temperature" not in anthropic_request_kwargs(SONNET_55, temperature=0.7)
    assert "temperature" not in anthropic_request_kwargs(HAIKU_55, temperature=0)
    assert anthropic_request_kwargs(UNKNOWN, temperature=0.7) == {}
    assert anthropic_request_kwargs("", temperature=0.7) == {}


def test_request_kwargs_temperature_on_legacy():
    assert anthropic_request_kwargs(SONNET_46, temperature=0.7) == {"temperature": 0.7}
    assert anthropic_request_kwargs(HAIKU_45, temperature=0) == {"temperature": 0}
    assert anthropic_request_kwargs(HAIKU_45_BARE, temperature=0) == {"temperature": 0}
    assert anthropic_request_kwargs(SONNET_46) == {}
    # Not a Haiku 4.5 id: suffix must be an 8-digit date.
    assert anthropic_request_kwargs("claude-haiku-4-5-latest", temperature=0) == {}


def test_effort_read_at_call_time(monkeypatch):
    monkeypatch.setattr(config, "SONNET_5_5_EFFORT", "low")
    monkeypatch.setattr(config, "HAIKU_5_5_EFFORT", "high")
    _set_models(monkeypatch, SONNET_55, HAIKU_55)
    assert _payload(chat_models.get_generator_model())["output_config"] == {"effort": "low"}
    assert _payload(chat_models.get_enhancer_model())["output_config"] == {"effort": "high"}


# ---------------------------------------------------------------------------
# Effort env vars at config load (subprocess, dotenv disabled)
# ---------------------------------------------------------------------------

def _load_config_in_subprocess(extra_env: dict, code: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items()
           if k not in ("LARGE_LLM", "SMALL_LLM", "SONNET_5_5_EFFORT", "HAIKU_5_5_EFFORT")}
    env.update({
        "ANTHROPIC_API_KEY": "offline",
        "PINECONE_API_KEY": "offline",
        "DEEN_DENSE_INDEX_NAME": "test-dense",
        "DEEN_SPARSE_INDEX_NAME": "test-sparse",
    })
    env.update(extra_env)
    prelude = "import dotenv; dotenv.load_dotenv = lambda *a, **k: False\n"
    return subprocess.run(
        [sys.executable, "-c", prelude + code],
        cwd=_PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=60,
    )


def test_effort_env_override_honoured():
    proc = _load_config_in_subprocess(
        {"SONNET_5_5_EFFORT": "Low", "HAIKU_5_5_EFFORT": "high"},
        "import core.config as c; print(c.SONNET_5_5_EFFORT, c.HAIKU_5_5_EFFORT)",
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["low", "high"]


def test_effort_env_empty_means_default():
    proc = _load_config_in_subprocess(
        {"SONNET_5_5_EFFORT": "", "HAIKU_5_5_EFFORT": "  "},
        "import core.config as c; print(c.SONNET_5_5_EFFORT, c.HAIKU_5_5_EFFORT)",
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["high", "medium"]


@pytest.mark.parametrize("var", ["SONNET_5_5_EFFORT", "HAIKU_5_5_EFFORT"])
@pytest.mark.parametrize("value", ["xhigh", "max", "bogus"])
def test_invalid_effort_raises_at_config_load(var, value):
    proc = _load_config_in_subprocess({var: value}, "import core.config")
    assert proc.returncode != 0
    assert "ValueError" in proc.stderr
    assert var in proc.stderr


# ---------------------------------------------------------------------------
# bind_json_schema
# ---------------------------------------------------------------------------

class _Schema(BaseModel):
    category: Literal["A", "B"]


def _bound_payload(bound) -> dict:
    return bound.bound._get_request_payload([HumanMessage(content="hi")], **bound.kwargs)


@pytest.mark.parametrize("model", [SONNET_55, HAIKU_55])
def test_bind_json_schema_keeps_effort_on_5_5(monkeypatch, model):
    _set_models(monkeypatch, model, model)
    base = chat_models.get_classifier_model()
    payload = _bound_payload(bind_json_schema(base, _Schema))
    oc = payload["output_config"]
    assert oc["effort"] == (config.SONNET_5_5_EFFORT if model == SONNET_55 else config.HAIKU_5_5_EFFORT)
    assert oc["format"]["type"] == "json_schema"
    schema = oc["format"]["schema"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["category"]["enum"] == ["A", "B"]
    for key in ("tools", "tool_choice", "betas", "temperature"):
        assert key not in payload
    # The base model's own model_kwargs are not mutated.
    assert "format" not in base.model_kwargs["output_config"]


@pytest.mark.parametrize("model", [SONNET_46, HAIKU_45, UNKNOWN])
def test_bind_json_schema_format_only_on_legacy(monkeypatch, model):
    _set_models(monkeypatch, model, model)
    payload = _bound_payload(bind_json_schema(chat_models.get_classifier_model(), _Schema))
    assert set(payload["output_config"]) == {"format"}
    for key in ("tools", "tool_choice", "betas", "thinking"):
        assert key not in payload


def test_bind_json_schema_tolerates_test_doubles():
    from unittest.mock import MagicMock

    double = MagicMock()
    bind_json_schema(double, _Schema)
    (kwargs,) = [c.kwargs for c in double.bind.call_args_list]
    assert kwargs["output_config"]["format"]["type"] == "json_schema"
    assert "effort" not in kwargs["output_config"]


# ---------------------------------------------------------------------------
# Default model IDs (DEE-72 switch) with LARGE_LLM / SMALL_LLM absent
# ---------------------------------------------------------------------------

def test_defaults_are_5_5_when_env_absent():
    proc = _load_config_in_subprocess(
        {},
        "import core.config as c; from agents.config.agent_config import ModelConfig; "
        "print(c.LARGE_LLM, c.SMALL_LLM, ModelConfig().agent_model)",
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["claude-sonnet-5-5", "claude-haiku-5-5", "claude-sonnet-5-5"]


def test_model_config_follows_large_llm():
    proc = _load_config_in_subprocess(
        {"LARGE_LLM": "claude-sonnet-4-6", "SMALL_LLM": "claude-haiku-4-5-20251001"},
        "import core.config as c; from agents.config.agent_config import ModelConfig; "
        "print(c.LARGE_LLM, c.SMALL_LLM, ModelConfig().agent_model)",
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["claude-sonnet-4-6", "claude-haiku-4-5-20251001", "claude-sonnet-4-6"]
