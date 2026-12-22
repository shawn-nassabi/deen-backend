import re
from typing import Any, Optional

import anthropic
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import SystemMessage
from pydantic import BaseModel

from core.config import ANTHROPIC_API_KEY


def make_cached_system_message(text: str) -> SystemMessage:
    """Returns a SystemMessage with cache_control for Anthropic prompt caching.

    Uses structured content-block format (list of dicts) rather than a plain string.
    This is required because ChatPromptTemplate.format_messages() strips cache_control
    from plain-string content (GitHub #26701). The list format preserves cache_control
    through LangChain's Anthropic integration.

    The cache_control breakpoint tells Anthropic to cache everything up to and including
    this message as a single prefix (tools + system prompt). The minimum cacheable
    prefix depends on the model (Sonnet 4.6: 1024 tokens; Sonnet 5.5 and Haiku 5.5:
    512; Haiku 4.5: 4096) — treat runtime `cache_creation_input_tokens > 0` as ground
    truth. Prefixes below the minimum silently don't cache.
    """
    return SystemMessage(content=[
        {
            "type": "text",
            "text": text,
            "cache_control": {"type": "ephemeral"},
        }
    ])


# DEE-51 set max_retries=5 for overload spikes; token-cost DEE-60 Phase 4
# flattens the retry stack: every call site is ALSO wrapped in
# @anthropic_retry (2 outer attempts), so SDK-level 2 x outer 2 = up to 6
# billed HTTP attempts per logical call under 429/529 — resilient without the
# previous 18-attempt worst case.
_ANTHROPIC_MAX_RETRIES = 2
_ANTHROPIC_TIMEOUT_S = 60
# DEE-72: the generator and SEA get a longer timeout. An answer that fit in
# 4096 tokens on Sonnet 4.6 is ~5,300 tokens on the 5.5 tokenizer, and SEA's
# 6000-token JSON can take longer than 60s too (both non-streaming);
# gunicorn allows 180s.
_GENERATOR_TIMEOUT_S = 120


# --- Per-model request settings (DEE-72) ------------------------------------
#
# The ONE place that decides which request settings a model gets. Either of
# LARGE_LLM / SMALL_LLM (and a client's agent_model override) may name any of
# these, so the settings are keyed by model, never by slot.
#
#   claude-sonnet-5-5   thinking between_tools (its thinking-off setting),
#                       effort SONNET_5_5_EFFORT, no sampling parameters
#   claude-haiku-5-5    thinking disabled, effort HAIKU_5_5_EFFORT,
#                       no sampling parameters
#   claude-sonnet-4-6   nothing extra; temperature only when a caller asks
#   claude-haiku-4-5    (with or without date suffix) same as Sonnet 4.6
#   anything else       nothing at all — omitting a setting is always valid,
#                       sending a wrong one is a 400.
_SONNET_5_5 = "claude-sonnet-5-5"
_HAIKU_5_5 = "claude-haiku-5-5"
_SAMPLING_OK = re.compile(r"^(claude-sonnet-4-6|claude-haiku-4-5(-\d{8})?)$")


def anthropic_request_kwargs(
    model: str,
    *,
    temperature: Optional[float] = None,
    effort_level: Optional[str] = None,
) -> dict:
    """Return the ChatAnthropic constructor kwargs (beyond model/api_key/
    max_tokens/retries/timeout) that `model` accepts.

    Returns fresh dicts on every call (callers may mutate them). Effort is read
    from core.config at call time and travels in model_kwargs["output_config"].
    `temperature` is passed through only to models that accept sampling
    parameters; it is silently dropped for the 5.5 models and unknown models.

    `effort_level` is the per-request answer effort (DEE-61, core.effort_level):
    "quick" gives Sonnet 5.5 QUICK_SONNET_5_5_EFFORT (medium or high); every
    other model, and None / "high", get exactly the default settings.
    """
    import core.config as config

    name = (model or "").strip()
    if name == _SONNET_5_5:
        effort = (
            config.QUICK_SONNET_5_5_EFFORT
            if effort_level == "quick"
            else config.SONNET_5_5_EFFORT
        )
        return {
            "thinking": {"type": "between_tools"},
            "model_kwargs": {"output_config": {"effort": effort}},
        }
    if name == _HAIKU_5_5:
        return {
            "thinking": {"type": "disabled"},
            "model_kwargs": {"output_config": {"effort": config.HAIKU_5_5_EFFORT}},
        }
    if _SAMPLING_OK.match(name) and temperature is not None:
        return {"temperature": temperature}
    return {}


def bind_json_schema(model: Any, schema: type[BaseModel]):
    """Bind JSON-schema structured output (`output_config.format`) to `model`.

    Replaces `with_structured_output`, which forces tool_choice (a 400 on
    Sonnet 5.5). `model.bind(output_config=...)` REPLACES the model's
    model_kwargs["output_config"], so the existing effort setting is merged
    in. The returned Runnable yields an AIMessage whose text is the JSON;
    parse it with core.llm_response.parse_structured. Tolerates test doubles
    whose model_kwargs is not a dict.
    """
    model_kwargs = getattr(model, "model_kwargs", None)
    existing = model_kwargs.get("output_config") if isinstance(model_kwargs, dict) else None
    output_config = dict(existing) if isinstance(existing, dict) else {}
    output_config["format"] = {
        "type": "json_schema",
        "schema": anthropic.transform_schema(schema),
    }
    return model.bind(output_config=output_config)


def _build_model(
    model: str,
    max_tokens: int,
    *,
    temperature: Optional[float] = None,
    timeout: int = _ANTHROPIC_TIMEOUT_S,
    effort_level: Optional[str] = None,
) -> ChatAnthropic:
    return ChatAnthropic(
        model=model,
        api_key=ANTHROPIC_API_KEY,
        max_tokens=max_tokens,
        max_retries=_ANTHROPIC_MAX_RETRIES,
        timeout=timeout,
        **anthropic_request_kwargs(model, temperature=temperature, effort_level=effort_level),
    )


# DEE-61: max_tokens backstop for quick answers (target ~150 words). A cost
# backstop only — the length comes from the prompt directive.
_QUICK_GENERATOR_MAX_TOKENS = 2000


def get_generator_model(quick: bool = False):
    """Returns ChatAnthropic for long-form generation (fiqh answers, general responses).

    max_tokens 8000: a benchmark answer reached 4,090 tokens on Sonnet 4.6, and
    the 5.5 tokenizer uses ~30% more tokens for the same text. Timeout 120s
    (see _GENERATOR_TIMEOUT_S).

    quick=True (DEE-61, non-fiqh `effort_level=quick` answers only): quick
    model effort and a 2000-token max_tokens backstop. The fiqh path always
    calls this with no argument.
    """
    from core.config import LARGE_LLM
    if quick:
        return _build_model(
            LARGE_LLM,
            _QUICK_GENERATOR_MAX_TOKENS,
            timeout=_GENERATOR_TIMEOUT_S,
            effort_level="quick",
        )
    return _build_model(LARGE_LLM, 8000, timeout=_GENERATOR_TIMEOUT_S)


def get_enhancer_model():
    """Returns ChatAnthropic for query enhancement, history summaries and primers.

    max_tokens 1024: non-Latin scripts and primer JSON could hit the old 512
    cap on the 5.5 tokenizer.
    """
    from core.config import SMALL_LLM
    return _build_model(SMALL_LLM, 1024)


def get_multilingual_small_model():
    """Returns ChatAnthropic (SMALL_LLM) for non-English primer output (DEE-63):
    baseline-primer translation and personalized primers in an app language.

    Same model and settings as get_enhancer_model, but max_tokens 4096: Arabic,
    Farsi and Urdu text takes several times the tokens of the English, and a
    truncated JSON reply would be thrown away.
    """
    from core.config import SMALL_LLM
    return _build_model(SMALL_LLM, 4096)


def get_classifier_model():
    """Returns ChatAnthropic for fiqh classification and decomposition (short outputs)."""
    from core.config import LARGE_LLM
    return _build_model(LARGE_LLM, 2048)


def get_sea_model():
    """Returns ChatAnthropic for SEA (Structured Evidence Assessment).

    max_tokens 6000: SEAResult JSON includes per-finding citation quotes that
    scale with evidence volume (20+ docs exceeded the classifier's 2048), and
    the 5.5 tokenizer uses ~30% more tokens. A truncated JSON fails validation
    and falls back to INSUFFICIENT. Timeout 120s, like the generator
    (6000 tokens may not fit in 60s).
    """
    from core.config import LARGE_LLM
    return _build_model(LARGE_LLM, 6000, timeout=_GENERATOR_TIMEOUT_S)


def get_translator_model():
    """Returns ChatAnthropic for translation.

    Asks for temperature=0 (deterministic) — sent only to models that accept
    sampling parameters (Sonnet 4.6 / Haiku 4.5), dropped on the 5.5 models.
    """
    from core.config import LARGE_LLM
    return _build_model(LARGE_LLM, 2048, temperature=0)
